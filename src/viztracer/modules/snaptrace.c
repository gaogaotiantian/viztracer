// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stddef.h>
#include <stdlib.h>
#if !defined(_WIN32)
#include <sched.h>
#endif
#include <frameobject.h>
#if _WIN32
#include <windows.h>
#elif defined(__APPLE__)
#include <pthread.h>
#elif defined(__FreeBSD__)
#include <pthread_np.h>
#else
#include <pthread.h>
#include <sys/syscall.h>
#endif

#include "pythoncapi_compat.h"
#include "snaptrace.h"
#include "quicktime.h"
#include "util.h"
#include "eventnode.h"

#if PY_VERSION_HEX < 0x030D0000
// 3.11 and 3.12 only have GIL builds, where every access to collecting and
// in_callback is protected by the GIL. Plain accesses are enough; the names
// keep one code path.
#define _Py_atomic_load_int(addr) (*(addr))
#define _Py_atomic_store_int(addr, value) (*(addr) = (value))
#define _Py_atomic_store_int_release(addr, value) (*(addr) = (value))
#endif


TracerObject* curr_tracer = NULL;
PyObject* threading_module = NULL;
PyObject* multiprocessing_module = NULL;
PyObject* json_module = NULL;
PyObject* asyncio_module = NULL;
PyObject* asyncio_tasks_module = NULL;
PyObject* trio_module = NULL;
PyObject* trio_lowlevel_module = NULL;
PyObject* sys_module = NULL;
PyObject* sys_monitoring_missing = NULL;

PyObject* curr_task_getters[2] = {0};

#ifdef Py_GIL_DISABLED
static PyMutex snaptrace_mutex = {0};
#endif

// =============================================================================
// Utility function
// =============================================================================

int64_t prev_ts = 0;

static inline int64_t
get_ts()
{
#if defined(QUICKTIME_RDTSC)
    return get_system_ts();
#else
    int64_t curr_ts = get_system_ts();
    if (curr_ts <= prev_ts) {
        // We use artificial timestamp to avoid timestamp conflict.
        // 20 ns should be a safe granularity because that's normally
        // how long clock_gettime() takes.
        // It's possible to have three same timestamp in a row so we
        // need to check if curr_ts <= prev_ts instead of ==
#if !defined(_WIN32)
        // Win32's time unit is too coarse, we can't even add 1.
        curr_ts = prev_ts + 20;
#endif
    }
    prev_ts = curr_ts;
    return curr_ts;
#endif
}

// startswith(PyUnicode_AsUTF8(s), prefix), without the calls in the common
// case: the UTF-8 form of an ASCII string is its data
static inline int
unicode_startswith(PyObject* s, const char* prefix, size_t prefix_len)
{
    if (PyUnicode_IS_COMPACT_ASCII(s)) {
        return (size_t)PyUnicode_GET_LENGTH(s) >= prefix_len &&
               memcmp(PyUnicode_DATA(s), prefix, prefix_len) == 0;
    }
    const char* utf8 = PyUnicode_AsUTF8(s);
    if (utf8 != NULL) {
        return startswith(utf8, prefix);
    }

    // The string contains lone surrogates, which can't be encoded to
    // UTF-8. It may still start with the prefix, compare code points.
    PyErr_Clear();
    PyObject* prefix_obj = PyUnicode_DecodeUTF8(prefix, (Py_ssize_t)prefix_len, NULL);
    if (prefix_obj == NULL) {
        PyErr_Clear();
        return 0;
    }
    Py_ssize_t ret = PyUnicode_Tailmatch(s, prefix_obj, 0, PyUnicode_GET_LENGTH(s), -1);
    Py_DECREF(prefix_obj);
    if (ret < 0) {
        PyErr_Clear();
        return 0;
    }
    return ret > 0;
}

// Allocate the next node in the ring. Callers either hold snaptrace_mutex or
// call get_next_node(); nested critical sections on the same mutex suspend
// the outer one, so the mutex must be taken exactly once per operation.
static inline struct EventNode*
get_next_node_unlocked(TracerObject* self)
{
    struct EventNode* node = NULL;

    node = self->buffer + self->buffer_tail_idx;
    // This is actually faster than modulo
    self->buffer_tail_idx = self->buffer_tail_idx + 1;
    if (self->buffer_tail_idx >= self->buffer_size) {
        self->buffer_tail_idx = 0;
    }
    if (self->buffer_tail_idx == self->buffer_head_idx) {
        self->buffer_head_idx = self->buffer_head_idx + 1;
        if (self->buffer_head_idx >= self->buffer_size) {
            self->buffer_head_idx = 0;
        }
        clear_node(self->buffer + self->buffer_tail_idx);
    } else {
        self->total_entries += 1;
    }

    return node;
}

static inline struct EventNode*
get_next_node(TracerObject* self)
{
    struct EventNode* node;
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    node = get_next_node_unlocked(self);
    SNAPTRACE_THREAD_PROTECT_END();
    return node;
}

static void
log_func_args(struct FunctionNode* node, PyFrameObject* frame, PyObject* log_func_repr)
{
    PyObject* func_arg_dict = PyDict_New();
    PyCodeObject* code = PyFrame_GetCode(frame);
    PyObject* names = PyCode_GetVarnames(code);

#if PY_VERSION_HEX >= 0x030D0000
    PyObject* locals = PyEval_GetFrameLocals();
#else
    PyObject* locals = PyEval_GetLocals();
#endif

    int idx = 0;
    if (!node->args) {
        node->args = PyDict_New();
    }

    int name_length = code->co_argcount + code->co_kwonlyargcount;
    if (code->co_flags & CO_VARARGS) {
        name_length ++;
    }

    if (code->co_flags & CO_VARKEYWORDS) {
        name_length ++;
    }

    while (idx < name_length) {
        // Borrowed
        PyObject* name = PyTuple_GET_ITEM(names, idx);
        PyObject* value = PyDict_GetItem(locals, name);
        PyObject* repr = NULL;
        // New
        if (!value) {
            // The argument was deleted, like `del x` in the function body
            repr = PyUnicode_FromString("<NULL>");
        } else if (log_func_repr) {
            repr = PyObject_CallOneArg(log_func_repr, value);
        } else {
            repr = PyObject_Repr(value);
        }
        if (!repr) {
            repr = PyUnicode_FromString("Not Displayable");
            PyErr_Clear();
        }
        PyDict_SetItem(func_arg_dict, name, repr);
        Py_DECREF(repr);
        idx++;
    }

#if PY_VERSION_HEX >= 0x030D0000
    Py_DECREF(locals);
#endif

    PyDict_SetItemString(node->args, "func_args", func_arg_dict);
    Py_DECREF(func_arg_dict);

    Py_XDECREF(code);
    Py_XDECREF(names);
}

static void
verbose_printf(TracerObject* self, int v, const char* fmt, ...)
{
    va_list args;
    if (self->verbose >= v) {
        va_start(args, fmt);
        vprintf(fmt, args);
        va_end(args);
        fflush(stdout);
    }
}

void
clear_stack(struct FunctionNode** stack_top) {
    Py_CLEAR((*stack_top)->args);
    Py_CLEAR((*stack_top)->func);
    while ((*stack_top)->prev) {
        (*stack_top) = (*stack_top) -> prev;
        Py_CLEAR((*stack_top)->args);
        Py_CLEAR((*stack_top)->func);
    }
}

// =============================================================================
// Thread info related functions
// =============================================================================

// Return the name of the thread bootstrapping in the current frame, or NULL
// if the current frame is not a Thread bootstrap
static PyObject*
thread_name_from_bootstrap_frame(void)
{
    PyFrameObject* frame = PyEval_GetFrame();
    if (!frame) {
        return NULL;
    }
    PyCodeObject* code = PyFrame_GetCode(frame);
    int is_bootstrap = PyUnicode_CompareWithASCIIString(code->co_name, "_bootstrap") == 0;
    Py_DECREF(code);
    if (!is_bootstrap) {
        return NULL;
    }

    PyObject* thread = PyFrame_GetVarString(frame, "self");
    if (!thread) {
        PyErr_Clear();
        return NULL;
    }

    PyObject* thread_name = NULL;
    // Only trust a real Thread. A subclass may override "name" with
    // something that is not a string, but current_thread() would still give
    // a _DummyThread here, so use a placeholder for it
    PyObject* thread_type = PyObject_GetAttrString(threading_module, "Thread");
    if (thread_type && PyObject_IsInstance(thread, thread_type) == 1) {
        thread_name = PyObject_GetAttrString(thread, "name");
        if (!thread_name || !PyUnicode_Check(thread_name)) {
            Py_XDECREF(thread_name);
            thread_name = PyUnicode_FromString("Unknown");
        }
    }
    Py_XDECREF(thread_type);
    Py_DECREF(thread);
    PyErr_Clear();
    return thread_name;
}

// Out of line, so get_thread_info() is small enough to inline
static Py_NO_INLINE struct ThreadInfo*
snaptrace_createthreadinfo(TracerObject* self) {
    struct ThreadInfo* info = PyMem_Calloc(1, sizeof(struct ThreadInfo));
    info->stack_top = (struct FunctionNode*) PyMem_Calloc(1, sizeof(struct FunctionNode));

#if _WIN32  
    info->tid = GetCurrentThreadId();
#elif defined(__APPLE__)
    __uint64_t tid = 0;
    if (pthread_threadid_np(NULL, &tid)) {
        info->tid = (unsigned long)pthread_self();
    } else {
        info->tid = tid;
    }
#elif defined(__FreeBSD__)
    info->tid = pthread_getthreadid_np();
#else
    info->tid = syscall(SYS_gettid);
#endif

#if _WIN32
    TlsSetValue(self->dwTlsIndex, info);
#else
    pthread_setspecific(self->thread_key, info);
#endif

    PyGILState_STATE state = PyGILState_Ensure();
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);

    // On Python >= 3.12, the first traced event of a new thread is
    // Thread._bootstrap, which runs before threading registers the thread in
    // _active, so current_thread() would return a _DummyThread there. Read
    // the name from the frame's "self" instead -- it is the Thread object,
    // whose name is already final.
    PyObject* thread_name = thread_name_from_bootstrap_frame();

    if (!thread_name) {
        PyObject* current_thread = PyObject_CallMethod(threading_module, "current_thread", "");
        if (!current_thread) {
            PyErr_SetString(PyExc_RuntimeError, "Failed to get current thread");
            goto cleanup;
        }
        thread_name = PyObject_GetAttrString(current_thread, "name");
        if (!thread_name || !PyUnicode_Check(thread_name)) {
            // It's okay not having a proper name
            PyErr_Clear();
            Py_XDECREF(thread_name);
            thread_name = PyUnicode_FromString("Unknown");
        }

        Py_DECREF(current_thread);
    }

    // Check for existing node for the same tid first
    struct MetadataNode* node = self->metadata_head;
    int found_node = 0;

    while (node) {
        if (node->tid == info->tid) {
            Py_DECREF(node->name);
            node->name = thread_name;
            node->thread_info = info;
            info->metadata_node = node;
            found_node = 1;
            break;
        }
        node = node->next;
    }

    if (!found_node) {
        node = (struct MetadataNode*) PyMem_Calloc(1, sizeof(struct MetadataNode));
        if (!node) {
            PyErr_SetString(PyExc_RuntimeError, "Out of memory!");
            info = NULL;
            goto cleanup;
        }
        node->name = thread_name;
        node->tid = info->tid;
        node->thread_info = info;
        info->metadata_node = node;
        node->next = self->metadata_head;
        self->metadata_head = node;
    }

    info->curr_task = NULL;
    info->curr_task_frame = NULL;

cleanup:

    SNAPTRACE_THREAD_PROTECT_END();
    PyGILState_Release(state);

    return info;
}

static inline struct ThreadInfo*
get_thread_info(TracerObject* self)
{
    // self is non-NULL value
    struct ThreadInfo* info = NULL;
#if _WIN32
    info = TlsGetValue(self->dwTlsIndex);
#else
    info = pthread_getspecific(self->thread_key);
#endif
    if (!info) {
        info = snaptrace_createthreadinfo(self);
    }
    return info;
}

static void
snaptrace_threaddestructor(void* key) {
    struct ThreadInfo* info = key;
    struct FunctionNode* tmp = NULL;
    if (info) {
        // A thread can exit after the interpreter is gone -- for example a
        // native thread pool that outlives Py_FinalizeEx() and is joined by a
        // C++ static destructor during exit(). There is no interpreter left
        // for PyGILState_Ensure() to attach to, so it would dereference
        // torn-down state and segfault. Leak the per-thread buffers instead;
        // the process is already on its way out.
        if (Py_IsFinalizing()) {
            return;
        }
        PyGILState_STATE state = PyGILState_Ensure();
        SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
        info->paused = 0;
        info->curr_stack_depth = 0;
        info->ignore_stack_depth = 0;
        info->tid = 0;
        if (info->stack_top) {
            while (info->stack_top->prev) {
                info->stack_top = info->stack_top->prev;
            }
            while (info->stack_top) {
                tmp = info->stack_top;
                Py_CLEAR(tmp->args);
                Py_CLEAR(tmp->func);
                info->stack_top = info->stack_top->next;
                PyMem_FREE(tmp);
            }
        }
        info->stack_top = NULL;
        Py_CLEAR(info->curr_task);
        Py_CLEAR(info->curr_task_frame);
        info->metadata_node->thread_info = NULL;
        PyMem_FREE(info);
        SNAPTRACE_THREAD_PROTECT_END();
        PyGILState_Release(state);
    }
}

// =============================================================================
// stop() vs. tracing callbacks
// =============================================================================

// stop() flushes the unfinished calls on the stack of every thread. Another
// thread could be in a tracing callback at the same time, pushing or popping
// its stack, or running Python code that releases the GIL -- an argument
// __repr__ can block even on GIL builds.
//
// A callback first checks collecting and skips the event if it is already 0,
// so callbacks arriving during stop() don't keep it waiting. Otherwise it
// raises its thread's in_callback and checks collecting again before touching
// the stack. stop() clears collecting and waits for raised in_callback flags.
// Both sides use seq_cst atomics, so either the callback's second check sees
// collecting == 0 and leaves the stack alone, or stop() sees in_callback and
// waits for the callback to end.

static inline int
callback_enter(TracerObject* self, struct ThreadInfo** info)
{
#ifdef Py_GIL_DISABLED
    if (!_Py_atomic_load_int(&self->collecting)) {
        return 0;
    }
    *info = get_thread_info(self);
    if (!*info) {
        if (!PyErr_Occurred()) {
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        }
        return -1;
    }
    _Py_atomic_store_int(&(*info)->in_callback, 1);
#else
    // Tracing callbacks check collecting in prepare_before_trace(), and the
    // sections that run Python code raise in_callback via python_enter().
    // stop() cannot run concurrently with a callback that holds the GIL.
    (void)self;
    (void)info;
#endif
    return 1;
}

static inline void
callback_exit(struct ThreadInfo* info)
{
    if (info) {
        _Py_atomic_store_int_release(&info->in_callback, 0);
    }
}

// Anything that can run Python code inside a callback or a public tracing
// API must be wrapped in python_enter()/python_exit(): the code may release
// the GIL or call stop(), and stop() must wait for it (via in_callback)
// instead of flushing the state under it.
//
// Free-threaded builds already raise in_callback for whole tracing callbacks
// in callback_enter(), so a nested python_enter() does nothing and its
// python_exit() must not clear the flag.
static inline int
python_enter(struct ThreadInfo* info)
{
    if (_Py_atomic_load_int(&info->in_callback)) {
        return 0;
    }
    _Py_atomic_store_int(&info->in_callback, 1);
    return 1;
}

static inline void
python_exit(struct ThreadInfo* info, int guarded)
{
    if (guarded) {
        _Py_atomic_store_int_release(&info->in_callback, 0);
    }
}

// Drop every call left on the stack, e.g. after stop() skipped this
// thread's stack because the thread itself was inside a callback
static void
drop_stack(struct ThreadInfo* info)
{
    struct FunctionNode* func_node = info->stack_top;
    while (func_node->prev) {
        Py_CLEAR(func_node->args);
        Py_CLEAR(func_node->func);
        func_node = func_node->prev;
    }
    info->stack_top = func_node;
    info->curr_stack_depth = 0;
}

static inline int
is_collecting(TracerObject* self)
{
    return _Py_atomic_load_int(&self->collecting);
}

static void
stop_collecting(TracerObject* self, struct ThreadInfo* curr_info)
{
    int busy = 1;

    _Py_atomic_store_int(&self->collecting, 0);

    while (busy) {
        busy = 0;
        // The mutex keeps the thread infos from being freed while we read them
        SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
        struct MetadataNode* node = self->metadata_head;
        while (node) {
            struct ThreadInfo* info = node->thread_info;
            if (info && info != curr_info && _Py_atomic_load_int(&info->in_callback)) {
                busy = 1;
                break;
            }
            node = node->next;
        }
        SNAPTRACE_THREAD_PROTECT_END();
        if (busy) {
            // Detach, so a callback that released the GIL can run and finish
            Py_BEGIN_ALLOW_THREADS
            // Let a thread preempted in a callback run and clear its flag.
#if _WIN32
            SwitchToThread();
#else
            sched_yield();
#endif
            Py_END_ALLOW_THREADS
        }
    }
}

#if !defined(_WIN32)
static void
snaptrace_atfork_child(void)
{
    // Only the forking thread survives a fork. The world is stopped before
    // fork(), but other threads can be parked inside a callback, and they
    // would never lower in_callback in the child. Another thread may also hold
    // snaptrace_mutex at fork time, and the child would wait on it forever.
#ifdef Py_GIL_DISABLED
    snaptrace_mutex = (PyMutex){0};
#endif
    if (curr_tracer) {
        struct MetadataNode* node = curr_tracer->metadata_head;
        while (node) {
            if (node->thread_info) {
                node->thread_info->in_callback = 0;
            }
            node = node->next;
        }
    }
}
#endif

// The add_* APIs don't go through prepare_before_trace(), so they follow the
// same protocol themselves: raise in_callback so stop() waits for an add in
// flight, and re-check collecting after raising -- an add that loses the race
// against stop() must bail out before touching the buffer. Returns the thread
// info to record with, or NULL when nothing should be recorded; *guarded_out
// must be passed to python_exit() when the add is done. On error an exception
// is set.
static inline struct ThreadInfo*
add_enter(TracerObject* self, int* guarded_out)
{
    *guarded_out = 0;

    if (!is_collecting(self)) {
        return NULL;
    }

    struct ThreadInfo* info = get_thread_info(self);
    if (!info) {
        if (!PyErr_Occurred()) {
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        }
        return NULL;
    }

    // An add_* called from Python code that is already guarded, like an
    // argument __repr__ calling add_instant, must not clear the outer
    // in_callback when it returns
    *guarded_out = python_enter(info);
    if (!is_collecting(self)) {
        python_exit(info, *guarded_out);
        *guarded_out = 0;
        return NULL;
    }

    return info;
}

// =============================================================================
// Tracing function, triggered when FEE
// =============================================================================

// This function is called before we actually start tracing.
//   * Prepare the thread info and create one if not exist
//   * Check if we should trace based on all the flags
//     * -1: Error
//     * 0: Not trace
//     * 1: Trace
int
prepare_before_trace(TracerObject* self, int is_call, struct ThreadInfo** info_out) {

    if (!is_collecting(self)) {
        return 0;
    }

    struct ThreadInfo* info = get_thread_info(self);

    if (!info) {
        self->collecting = 0;
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to create thread info. This should not happen.");
        return -1;
    }

    *info_out = info;

    if (info->paused) {
        return 0;
    }

    if (info->ignore_stack_depth > 0) {
        return 0;
    }

    if (CHECK_FLAG(self->check_flags, SNAPTRACE_MAX_STACK_DEPTH)) {
        if (is_call) {
            if (info->curr_stack_depth >= self->max_stack_depth) {
                return 0;
            }
        } else {
            if (info->curr_stack_depth > 0) {
                if (info->curr_stack_depth > self->max_stack_depth) {
                    return 0;
                }
            }
        }
    }

    return 1;
}

int
tracer_pycall_callback(TracerObject* self, PyCodeObject* code)
{
    struct ThreadInfo* info = NULL;

    if (prepare_before_trace(self, 1, &info) <= 0) {
        // For now we think -1 and 0 should both return because we should not
        // have the -1 case.
        goto cleanup_ignore;
    }

    PyObject* co_filename = code->co_filename;

    if (!CHECK_FLAG(self->check_flags, SNAPTRACE_TRACE_SELF)) {
        if (self->lib_file_path && co_filename && PyUnicode_Check(co_filename) &&
                unicode_startswith(co_filename, self->lib_file_path, self->lib_file_path_len)) {
            goto cleanup_ignore;
        }
    }

    if (CHECK_FLAG(self->check_flags, SNAPTRACE_INCLUDE_FILES | SNAPTRACE_EXCLUDE_FILES)) {
        if (info->ignore_stack_depth == 0) {
            PyObject* files = NULL;
            int record = 0;
            int is_include = CHECK_FLAG(self->check_flags, SNAPTRACE_INCLUDE_FILES);
            if (is_include) {
                files = self->include_files;
                record = 0;
            } else {
                files = self->exclude_files;
                record = 1;
            }
            Py_ssize_t length = PyList_GET_SIZE(files);
            for (int i = 0; i < length; i++) {
                PyObject* f = PyList_GET_ITEM(files, i);
                if (PyUnicode_Tailmatch(co_filename, f, 0, PyUnicode_GET_LENGTH(co_filename), -1) > 0) {
                    record = 1 - record;
                    break;
                }
            }
            if (record == 0) {
                goto cleanup_ignore;
            }
        } else {
            goto cleanup_ignore;
        }
    }

    if (CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_FROZEN)) {
        if (unicode_startswith(co_filename, "<frozen", 7)) {
            goto cleanup_ignore;
        }
    }

    if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC) &&
            info->curr_task == NULL &&
            (code->co_flags & CO_COROUTINE) != 0) {
        PyObject* curr_task = NULL;
        info->paused = 1;
        for (size_t i = 0; i < sizeof(curr_task_getters)/sizeof(curr_task_getters[0]); i++) {
            if (curr_task_getters[i] != NULL) {
                curr_task = PyObject_CallNoArgs(curr_task_getters[i]);
                if (!curr_task) {
                    PyErr_Clear();  // RuntimeError, probably
                } else if (curr_task != Py_None) {
                    break;  // got a valid task
                } else {
                    Py_CLEAR(curr_task);
                }
            }
        }
        info->paused = 0;
        // The task getter can release the GIL while another thread stops us.
        if (!is_collecting(self)) {
            Py_XDECREF(curr_task);
            return 0;
        }
        info->curr_task = curr_task ? curr_task : Py_NewRef(Py_None);
        info->curr_task_frame = (PyFrameObject*)Py_NewRef(PyEval_GetFrame());
    }

    // If it's a call, we need a new node, and we need to update the stack
    if (!info->stack_top->next) {
        info->stack_top->next = (struct FunctionNode*) PyMem_Calloc(1, sizeof(struct FunctionNode));
        info->stack_top->next->prev = info->stack_top;
    }
    info->stack_top = info->stack_top->next;
    info->stack_top->ts = get_ts();
    info->stack_top->func = Py_NewRef(code);
    if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_FUNCTION_ARGS)) {
        int guarded = python_enter(info);
        log_func_args(info->stack_top, PyEval_GetFrame(), self->log_func_repr);
        python_exit(info, guarded);
        if (info->flush_skipped) {
            // stop() ran inside the repr and skipped this thread's stack:
            // drop the call this callback pushed and the stale frames below it
            info->flush_skipped = 0;
            drop_stack(info);
            return 0;
        }
    }

    info->curr_stack_depth += 1;

    return 0;

cleanup_ignore:

    if (info) {
        info->ignore_stack_depth += 1;
        info->curr_stack_depth += 1;
    }

    return 0;
}

int
tracer_ccall_callback(TracerObject* self, PyCodeObject* code, PyObject* arg)
{
    struct ThreadInfo* info = NULL;

    if (prepare_before_trace(self, 1, &info) <= 0) {
        // For now we think -1 and 0 should both return because we should not
        // have the -1 case.
        goto cleanup_ignore;
    }

    PyCFunctionObject* cfunc = (PyCFunctionObject*) arg;

    if (cfunc->m_self == (PyObject*)self) {
        goto cleanup_ignore;
    }

    // If it's a call, we need a new node, and we need to update the stack
    if (!info->stack_top->next) {
        info->stack_top->next = (struct FunctionNode*) PyMem_Calloc(1, sizeof(struct FunctionNode));
        info->stack_top->next->prev = info->stack_top;
    }
    info->stack_top = info->stack_top->next;
    info->stack_top->ts = get_ts();
    info->stack_top->func = Py_NewRef(arg);

    info->curr_stack_depth += 1;

    return 0;

cleanup_ignore:

    if (info) {
        info->ignore_stack_depth += 1;
        info->curr_stack_depth += 1;
    }

    return 0;
}

int
tracer_pyreturn_callback(TracerObject* self, PyCodeObject* code, PyObject* arg)
{
    struct ThreadInfo* info = NULL;

    if (prepare_before_trace(self, 0, &info) <= 0) {
        // For now we think -1 and 0 should both return because we should not
        // have the -1 case.
        goto cleanup_ignore;
    }

    struct FunctionNode* stack_top = info->stack_top;
    if (stack_top->prev) {
        // if stack_top has prev, it's not the fake node so it's at least root
        int64_t dur = get_ts() - info->stack_top->ts;
        int log_this_entry = self->min_duration == 0 || dur_ts_to_ns(dur) >= self->min_duration;

        if (log_this_entry) {
            PyCodeObject* call_code = (PyCodeObject*) stack_top->func;

            if (!PyCode_Check(call_code) || call_code != code) {
                self->collecting = 0;
                PyErr_WarnEx(PyExc_RuntimeWarning,
                    "VizTracer: Unexpected function return, tracing is stopped", 1);
                return 0;
            }

            PyObject* retval = NULL;
            // arg is NULL if the function exits with an exception
            if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_RETURN_VALUE) && arg) {
                // The repr can run Python code that releases the GIL or calls
                // stop(); stop() must wait for it instead of flushing this
                // stack under it
                int guarded = python_enter(info);
                if (self->log_func_repr) {
                    retval = PyObject_CallOneArg(self->log_func_repr, arg);
                } else {
                    retval = PyObject_Repr(arg);
                }
                if (!retval) {
                    retval = PyUnicode_FromString("Not Displayable");
                    PyErr_Clear();
                }
                python_exit(info, guarded);
                if (info->flush_skipped) {
                    // stop() ran inside the repr and skipped this thread's
                    // stack: drop this call and the stale frames below it
                    info->flush_skipped = 0;
                    Py_XDECREF(retval);
                    drop_stack(info);
                    return 0;
                }
            }

            struct EventNode* node = get_next_node(self);

            node->ntype = FEE_NODE;
            node->ts = info->stack_top->ts;
            node->data.fee.dur = dur;
            node->tid = info->tid;
            node->data.fee.type = PyTrace_RETURN;
            // steal the reference when return
            node->data.fee.code = call_code;
            stack_top->func = NULL;
            node->data.fee.args = stack_top->args;
            stack_top->args = NULL;
            node->data.fee.retval = retval;

            if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
                node->data.fee.asyncio_task = Py_XNewRef(info->curr_task);
            }
        }
        // Finish return whether to log the data
        info->stack_top = info->stack_top->prev;

        Py_CLEAR(stack_top->args);
        Py_CLEAR(stack_top->func);

        if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC) &&
                info->curr_task &&
                PyEval_GetFrame() == info->curr_task_frame) {
            Py_CLEAR(info->curr_task);
            Py_CLEAR(info->curr_task_frame);
        }
    }

    if (info->curr_stack_depth > 0) {
        info->curr_stack_depth -= 1;
    } 

    return 0;

cleanup_ignore:

    if (info) {
        if (info->curr_stack_depth > 0) {
            info->curr_stack_depth -= 1;
        }

        if (info->ignore_stack_depth > 0) {
            info->ignore_stack_depth -= 1;
        }
    }

    return 0;
}

int
tracer_creturn_callback(TracerObject* self, PyCodeObject* code, PyObject* arg)
{
    struct ThreadInfo* info = NULL;

    if (prepare_before_trace(self, 0, &info) <= 0) {
        // For now we think -1 and 0 should both return because we should not
        // have the -1 case.
        goto cleanup_ignore;
    }

    struct FunctionNode* stack_top = info->stack_top;
    if (stack_top->prev) {
        // if stack_top has prev, it's not the fake node so it's at least root
        int64_t dur = get_ts() - info->stack_top->ts;
        int log_this_entry = self->min_duration == 0 || dur_ts_to_ns(dur) >= self->min_duration;

        if (log_this_entry) {
            PyCFunctionObject* cfunc = (PyCFunctionObject*) stack_top->func;

            if (!PyCFunction_Check(cfunc)) {
                self->collecting = 0;
                PyErr_WarnEx(PyExc_RuntimeWarning,
                    "VizTracer: Unexpected function return, tracing is stopped", 1);
                return 0;
            }

            struct EventNode* node = get_next_node(self);

            node->ntype = FEE_NODE;
            node->ts = info->stack_top->ts;
            node->data.fee.dur = dur;
            node->tid = info->tid;
            node->data.fee.type = PyTrace_C_RETURN;
            node->data.fee.ml_name = cfunc->m_ml->ml_name;
            if (cfunc->m_module) {
                // The function belongs to a module
                node->data.fee.m_module = Py_NewRef(cfunc->m_module);
            } else {
                // The function is a class method
                node->data.fee.m_module = NULL;
                if (cfunc->m_self) {
                    // It's not a static method, has __self__
                    node->data.fee.tp_name = cfunc->m_self->ob_type->tp_name;
                } else {
                    // It's a static method, does not have __self__
                    node->data.fee.tp_name = NULL;
                }
            }

            if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
                node->data.fee.asyncio_task = Py_XNewRef(info->curr_task);
            }
        }
        // Finish return whether to log the data
        info->stack_top = info->stack_top->prev;

        Py_CLEAR(stack_top->args);
        Py_CLEAR(stack_top->func);
    }


    if (info->curr_stack_depth > 0) {
        info->curr_stack_depth -= 1;
    }

    return 0;

cleanup_ignore:

    if (info) {
        if (info->curr_stack_depth > 0) {
            info->curr_stack_depth -= 1;
        }

        if (info->ignore_stack_depth > 0) {
            info->ignore_stack_depth -= 1;
        }
    }

    return 0;
}

// sys.setprofile mechanism

int
tracer_tracefunc(PyObject* obj, PyFrameObject* frame, int what, PyObject* arg)
{
    TracerObject* self = (TracerObject*) obj;
    int ret = 0;

    if (CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_C_FUNCTION) &&
            (what == PyTrace_C_CALL || what == PyTrace_C_RETURN || what == PyTrace_C_EXCEPTION)) {
        return 0;
    }

    PyCodeObject* code = PyFrame_GetCode(frame);

    switch (what) {
    case PyTrace_CALL:
        ret = tracer_pycall_callback(self, code);
        break;
    case PyTrace_C_CALL:
        ret = tracer_ccall_callback(self, code, arg);
        break;
    case PyTrace_RETURN:
        ret = tracer_pyreturn_callback(self, code, arg);
        break;
    case PyTrace_C_RETURN:
    case PyTrace_C_EXCEPTION:
        ret = tracer_creturn_callback(self, code, arg);
        break;
    default:
        return 0;
    }

    Py_DECREF(code);

    return ret;
}

static PyObject*
tracer_threadtracefunc(PyObject* obj, PyObject* args) 
{
    PyFrameObject* frame = NULL;
    char* event = NULL;
    PyObject* trace_args = NULL;
    int what = 0;
    if (!PyArg_ParseTuple(args, "OsO", &frame, &event, &trace_args)) {
        printf("Error when parsing arguments!\n");
        exit(1);
    }
    PyEval_SetProfile(tracer_tracefunc, obj);
    if (!strcmp(event, "call")) {
        what = PyTrace_CALL;
    } else if (!strcmp(event, "c_call")) {
        what = PyTrace_C_CALL;
    } else if (!strcmp(event, "return")) {
        what = PyTrace_RETURN;
    } else if (!strcmp(event, "c_return")) {
        what = PyTrace_C_RETURN;
    } else if (!strcmp(event, "c_exception")) {
        what = PyTrace_C_EXCEPTION;
    } else {
        printf("Unexpected event type: %s\n", event);
    }
    tracer_tracefunc(obj, frame, what, trace_args);
    Py_RETURN_NONE;
}

// sys.monitoring mechanism

// CALL pushes the C function on the stack and C_RETURN/C_RAISE pops it, so
// they must agree on which calls to trace.
static inline int
is_cfunc_call(PyObject* callable, PyObject* self_arg)
{
    if (Py_IS_TYPE(callable, &PyFunction_Type)) {
        // The most common case, skip the subtype check in PyCFunction_Check
        return 0;
    }
    if (PyCFunction_Check(callable)) {
        return 1;
    }
    if (Py_IS_TYPE(callable, &PyMethodDescr_Type)) {
        // Binding raises TypeError if self_arg is not an instance of the
        // descriptor's type, and the call raises it without our callback
        return self_arg != sys_monitoring_missing &&
               PyObject_TypeCheck(self_arg, PyDescr_TYPE(callable));
    }
    if (Py_IS_TYPE(callable, &PyMethod_Type)) {
        PyObject* func = PyMethod_GET_FUNCTION(callable);
        return func && PyCFunction_Check(func);
    }
    return 0;
}

// Return a new reference to the C function of a call accepted by is_cfunc_call()
static inline PyObject*
get_cfunc_from_callable(PyObject* callable, PyObject* self_arg)
{
    if (Py_IS_TYPE(callable, &PyMethodDescr_Type)) {
        /* For backwards compatibility need to
         * convert to builtin method */
        return Py_TYPE(callable)->tp_descr_get(
            callable, self_arg, (PyObject*)Py_TYPE(self_arg));
    }
    if (Py_IS_TYPE(callable, &PyMethod_Type)) {
        return Py_NewRef(PyMethod_GET_FUNCTION(callable));
    }
    return Py_NewRef(callable);
}

// sys.monitoring calls the callbacks with vectorcall. A PyCFunction would add
// cfunction_vectorcall_FASTCALL to every event, so the callbacks are the
// vectorcall slot of this minimal callable instead.
typedef struct {
    PyObject_HEAD
    vectorcallfunc vectorcall;
    TracerObject* tracer;
} MonitoringCallbackObject;

static PyObject*
_pystart_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    struct ThreadInfo* info = NULL;
    int entered = callback_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    PyCodeObject* code = (PyCodeObject*)args[0];
    int ret = tracer_pycall_callback(self, code);
    callback_exit(info);
    if (ret != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
pyreturn_callback(PyObject* callback, PyCodeObject* code, PyObject* arg)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    struct ThreadInfo* info = NULL;
    int entered = callback_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    int ret = tracer_pyreturn_callback(self, code, arg);
    callback_exit(info);
    if (ret != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
_pyreturn_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    return pyreturn_callback(callback, (PyCodeObject*)args[0], args[2]);
}

static PyObject*
_pyunwind_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    // args[2] is the exception, not a return value. Match PyTrace_RETURN,
    // which passes NULL when the function exits with an exception.
    return pyreturn_callback(callback, (PyCodeObject*)args[0], NULL);
}

static PyObject*
_ccall_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    PyCodeObject* code = (PyCodeObject*)args[0];
    if (!is_cfunc_call(args[2], args[3])) {
        Py_RETURN_NONE;
    }
    PyObject* cfunc = get_cfunc_from_callable(args[2], args[3]);
    if (!cfunc) {
        return NULL;
    }
    struct ThreadInfo* info = NULL;
    int entered = callback_enter(self, &info);
    if (entered <= 0) {
        Py_DECREF(cfunc);
        if (entered < 0) {
            return NULL;
        }
        Py_RETURN_NONE;
    }
    int ret = tracer_ccall_callback(self, code, cfunc);
    callback_exit(info);
    Py_DECREF(cfunc);
    if (ret != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
_creturn_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    PyCodeObject* code = (PyCodeObject*)args[0];
    // The function is taken from the stack, no need to bind a method descriptor
    if (!is_cfunc_call(args[2], args[3])) {
        Py_RETURN_NONE;
    }
    struct ThreadInfo* info = NULL;
    int entered = callback_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    int ret = tracer_creturn_callback(self, code, args[2]);
    callback_exit(info);
    if (ret != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static void
MonitoringCallback_dealloc(MonitoringCallbackObject* self)
{
    Py_XDECREF(self->tracer);
    Py_TYPE(self)->tp_free((PyObject*)self);
}

static PyTypeObject MonitoringCallbackType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "viztracer.snaptrace.MonitoringCallback",
    .tp_doc = "sys.monitoring callback of a Tracer",
    .tp_basicsize = sizeof(MonitoringCallbackObject),
    .tp_itemsize = 0,
    .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_VECTORCALL,
    .tp_vectorcall_offset = offsetof(MonitoringCallbackObject, vectorcall),
    .tp_dealloc = (destructor) MonitoringCallback_dealloc,
    // .tp_call is set in PyInit_snaptrace(), a function imported from the
    // Python DLL is not a constant initializer for MSVC
};

static PyObject*
monitoring_callback_new(vectorcallfunc func, TracerObject* tracer)
{
    MonitoringCallbackObject* callback = PyObject_New(MonitoringCallbackObject, &MonitoringCallbackType);
    if (!callback) {
        return NULL;
    }
    callback->vectorcall = func;
    callback->tracer = (TracerObject*)Py_NewRef(tracer);
    return (PyObject*)callback;
}

static struct {
    unsigned int event;
    vectorcallfunc callback;
} callback_table[] = {
    {PY_MONITORING_EVENT_PY_START, _pystart_callback},
    {PY_MONITORING_EVENT_PY_RESUME, _pystart_callback},
    {PY_MONITORING_EVENT_PY_THROW, _pystart_callback},
    {PY_MONITORING_EVENT_PY_RETURN, _pyreturn_callback},
    {PY_MONITORING_EVENT_PY_YIELD, _pyreturn_callback},
    {PY_MONITORING_EVENT_PY_UNWIND, _pyunwind_callback},
    {PY_MONITORING_EVENT_CALL, _ccall_callback},
    {PY_MONITORING_EVENT_C_RETURN, _creturn_callback},
    {PY_MONITORING_EVENT_C_RAISE, _creturn_callback},
    {0, NULL}
};

int
enable_monitoring(TracerObject* self)
{
    unsigned int all_events = 0;
    PyObject* monitoring = PyObject_GetAttrString(sys_module, "monitoring");
    if (!monitoring) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to access sys.monitoring");
        goto cleanup;
    }

    PyObject* ret = PyObject_CallMethod(monitoring, "use_tool_id",
                                        "is", SNAPTRACE_TOOL_ID, "viztracer");
    if (!ret) {
        PyErr_Clear();
        PyObject_CallMethod(monitoring, "free_tool_id", "i", SNAPTRACE_TOOL_ID);
        ret = PyObject_CallMethod(monitoring, "use_tool_id",
                                  "is", SNAPTRACE_TOOL_ID, "viztracer");
        if (!ret) {
            goto cleanup;
        }
    }
    Py_DECREF(ret);

    for (int i = 0; callback_table[i].callback != NULL; i++) {
        if (CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_C_FUNCTION) && 
                (callback_table[i].event == PY_MONITORING_EVENT_CALL ||
                 callback_table[i].event == PY_MONITORING_EVENT_C_RETURN ||
                 callback_table[i].event == PY_MONITORING_EVENT_C_RAISE)) {
            continue;
        }
        unsigned int event = (1 << callback_table[i].event);
        PyObject* callback = monitoring_callback_new(callback_table[i].callback, self);
        if (!callback) {
            goto cleanup;
        }

        PyObject* regsiter_result = PyObject_CallMethod(monitoring, "register_callback",
                                                        "iiO", SNAPTRACE_TOOL_ID, event, callback);
        Py_DECREF(callback);

        if (!regsiter_result) {
            goto cleanup;
        }
        Py_DECREF(regsiter_result);
        all_events |= event;
    }

    PyObject* event_result = PyObject_CallMethod(monitoring, "set_events",
                                                 "ii", SNAPTRACE_TOOL_ID, all_events);
    if (!event_result) {
        goto cleanup;
    }
    Py_DECREF(event_result);

cleanup:

    Py_XDECREF(monitoring);

    if (PyErr_Occurred()) {
        return -1;
    }

    return 0;
}

int disable_monitoring(TracerObject* self)
{
    PyObject* monitoring = PyObject_GetAttrString(sys_module, "monitoring");
    if (!monitoring) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to access sys.monitoring");
        goto cleanup;
    }

    PyObject* curr_tool = PyObject_CallMethod(monitoring, "get_tool", "i", SNAPTRACE_TOOL_ID);

    if (!curr_tool) {
        goto cleanup;
    }

    if (curr_tool == Py_None) {
        // No current tool, nothing to do
        Py_DECREF(curr_tool);
        goto cleanup;
    }

    PyObject* event_result = PyObject_CallMethod(monitoring, "set_events",
                                                 "ii", SNAPTRACE_TOOL_ID, 0);
    if (!event_result) {
        goto cleanup;
    }
    Py_DECREF(event_result);

    for (int i = 0; callback_table[i].callback != NULL; i++) {
        if (CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_C_FUNCTION) && 
                (callback_table[i].event == PY_MONITORING_EVENT_CALL ||
                 callback_table[i].event == PY_MONITORING_EVENT_C_RETURN ||
                 callback_table[i].event == PY_MONITORING_EVENT_C_RAISE)) {
            continue;
        }
        unsigned int event = (1 << callback_table[i].event);

        PyObject* regsiter_result = PyObject_CallMethod(monitoring, "register_callback",
                                                        "iiO", SNAPTRACE_TOOL_ID, event, Py_None);
        if (!regsiter_result) {
            goto cleanup;
        }
        Py_DECREF(regsiter_result);
    }

    PyObject* ret = PyObject_CallMethod(monitoring, "free_tool_id",
                                        "i", SNAPTRACE_TOOL_ID);
    if (!ret) {
        goto cleanup;
    }
    Py_DECREF(ret);

cleanup:

    Py_XDECREF(monitoring);

    if (PyErr_Occurred()) {
        return -1;
    }

    return 0;
}

// =============================================================================
// snaptrace.Tracer methods
// =============================================================================

static void
tracer__flush_unfinished(TracerObject* self, int flush_as_finish, struct ThreadInfo* curr_info)
{
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);

    struct MetadataNode* meta_node = self->metadata_head;
    while(meta_node) {
        struct ThreadInfo* info = meta_node->thread_info;

        // stop() can be called from Python code run by a callback of the
        // stopping thread itself, like an argument __repr__. Flushing that
        // thread's stack would clear the nodes under the callback, so it is
        // skipped and marked; the callback drops its own stack when it is
        // done with the Python code.
        if (info == NULL) {
            meta_node = meta_node->next;
            continue;
        }
        if (info == curr_info && _Py_atomic_load_int(&info->in_callback)) {
            info->flush_skipped = 1;
            meta_node = meta_node->next;
            continue;
        }

        // Detach both references while the thread info is protected. A
        // finalizer can suspend the critical section and allow it to be freed.
        PyObject* curr_task = info->curr_task;
        PyFrameObject* curr_task_frame = info->curr_task_frame;
        info->curr_task = NULL;
        info->curr_task_frame = NULL;
        struct FunctionNode* func_node = info->stack_top;

        while (func_node->prev && info->curr_stack_depth > 0) {
            // Fake a FEE node to get the name
            struct EventNode* fee_node = get_next_node_unlocked(self);

            fee_node->ntype = FEE_NODE;
            fee_node->ts = func_node->ts;
            fee_node->tid = meta_node->tid;

            if (flush_as_finish) {
                fee_node->data.fee.dur = get_ts() - func_node->ts;
            } else {
                fee_node->data.fee.dur = 0;
            }

            if (PyCode_Check(func_node->func)) {
                PyCodeObject* code = (PyCodeObject*) func_node->func;
                if (flush_as_finish) {
                    fee_node->data.fee.type = PyTrace_RETURN;
                } else {
                    fee_node->data.fee.type = PyTrace_CALL;
                }
                fee_node->data.fee.code = (PyCodeObject*)Py_NewRef(code);
            } else if (PyCFunction_Check(func_node->func)) {
                PyCFunctionObject* cfunc = (PyCFunctionObject*) func_node->func;
                if (flush_as_finish) {
                    fee_node->data.fee.type = PyTrace_C_RETURN;
                } else {
                    fee_node->data.fee.type = PyTrace_C_CALL;
                }
                fee_node->data.fee.ml_name = cfunc->m_ml->ml_name;
                if (cfunc->m_module) {
                    // The function belongs to a module
                    fee_node->data.fee.m_module = Py_NewRef(cfunc->m_module);
                } else {
                    // The function is a class method
                    fee_node->data.fee.m_module = NULL;
                    if (cfunc->m_self) {
                        // It's not a static method, has __self__
                        fee_node->data.fee.tp_name = cfunc->m_self->ob_type->tp_name;
                    } else {
                        // It's a static method, does not have __self__
                        fee_node->data.fee.tp_name = NULL;
                    }
                }
            }

            // Clean up the node
            Py_CLEAR(func_node->args);
            Py_CLEAR(func_node->func);

            func_node = func_node->prev;
            info->curr_stack_depth -= 1;
        }
        info->stack_top = func_node;
        meta_node = meta_node->next;
        Py_XDECREF(curr_task);
        Py_XDECREF(curr_task_frame);
    }

    SNAPTRACE_THREAD_PROTECT_END();
}

static PyObject*
tracer_start(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (curr_tracer) {
        printf("Warning! Overwrite tracer! You should not have two VizTracer recording at the same time!\n");
    } else {
        curr_tracer = self;
    }

    self->collecting = 1;
#if PY_VERSION_HEX >= 0x030C0000
    if (enable_monitoring(self) != 0) {
        return NULL;
    };
#else
    // Python: threading.setprofile(tracefunc)
    {
        static PyMethodDef ml = {"threadtracefunc", (PyCFunction)tracer_threadtracefunc, METH_VARARGS, "trace function"};
        PyObject* handler = PyCFunction_New(&ml, (PyObject*)self);

        if (PyObject_CallMethod(threading_module, "setprofile", "N", handler) == NULL) {
            perror("Failed to call threading.setprofile() properly");
            exit(-1);
        }
    }
    PyEval_SetProfile(tracer_tracefunc, (PyObject*)self);
#endif

    Py_RETURN_NONE;
}

static PyObject*
tracer_stop(TracerObject* self, PyObject* stop_option)
{
    if (self) {
        struct ThreadInfo* info = get_thread_info(self);
        if (!info) {
            self->collecting = 0;
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
            return NULL;
        }
        stop_collecting(self, info);

        if (PyUnicode_CheckExact(stop_option) &&
                strcmp(PyUnicode_AsUTF8(stop_option), "flush_as_finish") == 0) {
            tracer__flush_unfinished(self, 1, info);
        } else {
            tracer__flush_unfinished(self, 0, info);
        }
        info->curr_stack_depth = 0;
        info->ignore_stack_depth = 0;
        info->paused = 0;
    }

    curr_tracer = NULL;
#if PY_VERSION_HEX >= 0x030C0000
    if (disable_monitoring(self) != 0) {
        return NULL;
    }
#else
    PyEval_SetProfile(NULL, NULL);
    // threading.setprofile(None)
    PyObject* result = PyObject_CallMethod(threading_module, "setprofile", "O", Py_None);
    if (result != NULL) {
        Py_DECREF(result);
    }
#endif

    Py_RETURN_NONE;
}

static PyObject*
tracer_pause(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (self->collecting) {
        struct ThreadInfo* info = get_thread_info((TracerObject*)self);
        if (!info) {
            self->collecting = 0;
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
            return NULL;
        }

        if (!info->paused) {
            // When we enter this function, tracer.pause has been called.
            // We need to reduce the ignore_stack_depth to simulate the
            // returns from these two functions
            info->ignore_stack_depth -= 1;
            info->paused = 1;
#if PY_VERSION_HEX >= 0x030C0000
            if (disable_monitoring(self) != 0) {
                return NULL;
            }
#else
            PyEval_SetProfile(NULL, NULL);
#endif
            Py_RETURN_TRUE;
        }
    }

    Py_RETURN_FALSE;
}

static PyObject*
tracer_resume(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (self->collecting) {
        struct ThreadInfo* info = get_thread_info(self);
        if (!info) {
            self->collecting = 0;
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
            return NULL;
        }

        if (info->paused) {
            info->paused = 0;
#if PY_VERSION_HEX >= 0x030C0000
            if (enable_monitoring(self) != 0) {
                return NULL;
            }
#else
            PyEval_SetProfile(tracer_tracefunc, (PyObject*)self);
#endif
        }
    }

    Py_RETURN_NONE;
}

static PyObject*
get_asyncio_task_name(PyObject* task)
{
    // Return the task's name as a str, or "Task" if it can't be retrieved.
    // asyncio tasks have get_name(), trio tasks have name
    PyObject* name = PyObject_CallMethod(task, "get_name", NULL);
    if (name == NULL) {
        PyErr_Clear();
        name = PyObject_GetAttrString(task, "name");
    }
    if (name != NULL && !PyUnicode_Check(name)) {
        Py_SETREF(name, PyObject_Str(name));
    }
    if (name == NULL) {
        PyErr_Clear();
        name = PyUnicode_FromString("Task");
    }
    return name;
}

static PyObject*
tracer_load(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    PyObject* lst = PyList_New(0);

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    struct EventNode* curr = self->buffer + self->buffer_head_idx;
    PyObject* pid = NULL;
    PyObject* cat_fee = PyUnicode_FromString("FEE");
    PyObject* cat_instant = PyUnicode_FromString("INSTANT");
    PyObject* ph_B = PyUnicode_FromString("B");
    PyObject* ph_i = PyUnicode_FromString("i");
    PyObject* ph_X = PyUnicode_FromString("X");
    PyObject* ph_C = PyUnicode_FromString("C");
    PyObject* ph_M = PyUnicode_FromString("M");

    PyObject* key_ph = PyUnicode_FromString("ph");
    PyObject* key_cat = PyUnicode_FromString("cat");
    PyObject* key_pid = PyUnicode_FromString("pid");
    PyObject* key_tid = PyUnicode_FromString("tid");
    PyObject* key_ts = PyUnicode_FromString("ts");
    PyObject* key_dur = PyUnicode_FromString("dur");
    PyObject* key_name = PyUnicode_FromString("name");
    PyObject* key_args = PyUnicode_FromString("args");
    PyObject* key_s = PyUnicode_FromString("s");
    PyObject* key_id = PyUnicode_FromString("id");
    PyObject* key_return_value = PyUnicode_FromString("return_value");

    unsigned long counter = 0;
    unsigned long prev_counter = 0;
    struct MetadataNode* metadata_node = NULL;
    PyObject* task_dict = NULL;
    PyObject* func_name_dict = PyDict_New();

    if (self->fix_pid > 0) {
        pid = PyLong_FromLong(self->fix_pid);
    } else {
#if _WIN32
        pid = PyLong_FromLong(GetCurrentProcessId());
#else
        pid = PyLong_FromLong(getpid());
#endif
    }

    // == Load the metadata first ==
    //    Process Name
    {
        PyObject* dict = PyDict_New();
        PyObject* args = PyDict_New();
        PyObject* process_name_string = PyUnicode_FromString("process_name");
        PyObject* process_name = NULL;

        if (self->process_name) {
            process_name = Py_NewRef(self->process_name);
        } else {
            PyObject* current_process_method = PyObject_GetAttrString(multiprocessing_module, "current_process");
            if (!current_process_method) {
                perror("Failed to access multiprocessing.current_process()");
                exit(-1);
            }
            PyObject* current_process = PyObject_CallNoArgs(current_process_method);
            if (!current_process_method) {
                perror("Failed to access multiprocessing.current_process()");
                exit(-1);
            }
            process_name = PyObject_GetAttrString(current_process, "name");
            Py_DECREF(current_process_method);
            Py_DECREF(current_process);
        }
        
        PyDict_SetItem(dict, key_ph, ph_M);
        PyDict_SetItem(dict, key_pid, pid);
        PyDict_SetItem(dict, key_tid, pid);
        PyDict_SetItem(dict, key_name, process_name_string);
        Py_DECREF(process_name_string);
        PyDict_SetItem(args, key_name, process_name);
        PyDict_SetItem(dict, key_args, args);
        Py_DECREF(args);
        Py_DECREF(process_name);
        PyList_Append(lst, dict);
        Py_DECREF(dict);
    }

    //    Process Sort Index
    {
        PyObject* dict = PyDict_New();
        PyObject* args = PyDict_New();
        PyObject* process_name_string = PyUnicode_FromString("process_sort_index");

        PyDict_SetItem(dict, key_ph, ph_M);
        PyDict_SetItem(dict, key_pid, pid);
        PyDict_SetItem(dict, key_tid, pid);
        PyDict_SetItem(dict, key_name, process_name_string);
        PyDict_SetItemString(args, "sort_index", pid);
        Py_DECREF(process_name_string);
        PyDict_SetItem(dict, key_args, args);
        Py_DECREF(args);
        PyList_Append(lst, dict);
        Py_DECREF(dict);
    }
    
    //    Thread Name
    metadata_node = self->metadata_head;
    while (metadata_node) {
        PyObject* dict = PyDict_New();
        PyObject* args = PyDict_New();
        PyObject* tid = PyLong_FromLong(metadata_node->tid);
        PyObject* thread_name_string = PyUnicode_FromString("thread_name");

        PyDict_SetItem(dict, key_ph, ph_M);
        PyDict_SetItem(dict, key_pid, pid);
        PyDict_SetItem(dict, key_tid, tid);
        Py_DECREF(tid);
        PyDict_SetItem(dict, key_name, thread_name_string);
        Py_DECREF(thread_name_string);
        PyDict_SetItem(args, key_name, metadata_node->name);
        PyDict_SetItem(dict, key_args, args);
        Py_DECREF(args);
        metadata_node = metadata_node->next;
        PyList_Append(lst, dict);
        Py_DECREF(dict);
    }

    // Task Name if using LOG_ASYNC
    // We need to make up some thread id for the task
    if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
        task_dict = PyDict_New();
    }

    while (curr != self->buffer + self->buffer_tail_idx) {
        struct EventNode* node = curr;
        PyObject* dict = PyDict_New();
        PyObject* name = NULL;
        PyObject* tid = PyLong_FromLong(node->tid);
        PyObject* ts = PyFloat_FromDouble(system_ts_to_us(node->ts));

        PyDict_SetItem(dict, key_pid, pid);
        if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
            if (curr->data.fee.asyncio_task == NULL) {
                PyDict_SetItem(dict, key_tid, tid);
            } else {
                PyObject* task_id = PyLong_FromUnsignedLongLong(((uintptr_t)curr->data.fee.asyncio_task) & 0xffffff);
                PyDict_SetItem(dict, key_tid, task_id);
                if (!PyDict_Contains(task_dict, task_id)) {
                    PyObject* task_name = get_asyncio_task_name(curr->data.fee.asyncio_task);
                    PyDict_SetItem(task_dict, task_id, task_name);
                    Py_DECREF(task_name);
                }
                Py_DECREF(task_id);
            }
        } else {
            PyDict_SetItem(dict, key_tid, tid);
        }
        Py_DECREF(tid);
        PyDict_SetItem(dict, key_ts, ts);
        Py_DECREF(ts);

        switch (node->ntype) {
        case FEE_NODE:
            name = get_name_from_fee_node(node, func_name_dict);

            if (node->data.fee.type == PyTrace_CALL || node->data.fee.type == PyTrace_C_CALL) {
                PyDict_SetItem(dict, key_ph, ph_B);
            } else {
                PyDict_SetItem(dict, key_ph, ph_X);
                PyObject* dur = PyFloat_FromDouble(dur_ts_to_us(node->data.fee.dur));
                PyDict_SetItem(dict, key_dur, dur);
                Py_DECREF(dur);
            }
            PyDict_SetItem(dict, key_name, name);
            Py_DECREF(name);

            PyObject* arg_dict = Py_XNewRef(node->data.fee.args);
            if (node->data.fee.retval) {
                if (!arg_dict) {
                    arg_dict = PyDict_New();
                }
                PyDict_SetItem(arg_dict, key_return_value, node->data.fee.retval);
            }
            if (arg_dict) {
                PyDict_SetItem(dict, key_args, arg_dict);
                Py_DECREF(arg_dict);
            }

            PyDict_SetItem(dict, key_cat, cat_fee);
            break;
        case INSTANT_NODE:
            PyDict_SetItem(dict, key_ph, ph_i);
            PyDict_SetItem(dict, key_cat, cat_instant);
            PyDict_SetItem(dict, key_name, node->data.instant.name);
            PyDict_SetItem(dict, key_args, node->data.instant.args);
            PyDict_SetItem(dict, key_s, node->data.instant.scope);
            break;
        case COUNTER_NODE:
            PyDict_SetItem(dict, key_ph, ph_C);
            PyDict_SetItem(dict, key_name, node->data.counter.name);
            PyDict_SetItem(dict, key_args, node->data.counter.args);
            break;
        case OBJECT_NODE:
            PyDict_SetItem(dict, key_ph, node->data.object.ph);
            PyDict_SetItem(dict, key_id, node->data.object.id);
            PyDict_SetItem(dict, key_name, node->data.object.name);
            if (!(node->data.object.args == Py_None)) {
                PyDict_SetItem(dict, key_args, node->data.object.args);
            }
            break;
        case RAW_NODE:
            // We still need to tid from node and we need the pid
            tid = PyLong_FromLong(node->tid);

            Py_DECREF(dict);
            dict = node->data.raw;

            PyDict_SetItem(dict, key_pid, pid);
            PyDict_SetItem(dict, key_tid, tid);
            Py_DECREF(tid);

            Py_INCREF(dict);
            break;
        default:
            printf("Unknown Node Type!\n");
            exit(1);
        }
        clear_node(node);
        PyList_Append(lst, dict);
        Py_DECREF(dict);
        curr = curr + 1;
        if (curr == self->buffer + self->buffer_size) {
            curr = self->buffer;
        }

        counter += 1;
        if (counter - prev_counter > 10000 && (counter - prev_counter) / ((1 + self->total_entries)/100) > 0) {
            verbose_printf(self, 1, "Loading data, %lu / %lu\r", counter, self->total_entries);
            prev_counter = counter;
        }
    }

    if (task_dict) {
        Py_ssize_t pos = 0;
        PyObject* key = NULL;
        PyObject* value = NULL;
        while (PyDict_Next(task_dict, &pos, &key, &value)) {
            PyObject* dict = PyDict_New();
            PyObject* args = PyDict_New();
            PyObject* tid = key;
            PyObject* thread_name_string = PyUnicode_FromString("thread_name");

            PyDict_SetItem(dict, key_ph, ph_M);
            PyDict_SetItem(dict, key_pid, pid);
            PyDict_SetItem(dict, key_tid, tid);
            PyDict_SetItem(dict, key_name, thread_name_string);
            Py_DECREF(thread_name_string);
            PyDict_SetItem(args, key_name, value);
            PyDict_SetItem(dict, key_args, args);
            Py_DECREF(args);
            PyList_Append(lst, dict);
            Py_DECREF(dict);
        }
        Py_DECREF(task_dict);
    }

    verbose_printf(self, 1, "Loading finish                                        \n");
    Py_DECREF(pid);
    Py_DECREF(cat_fee);
    Py_DECREF(cat_instant);
    Py_DECREF(ph_B);
    Py_DECREF(ph_i);
    Py_DECREF(ph_X);
    Py_DECREF(ph_C);
    Py_DECREF(ph_M);
    Py_DECREF(func_name_dict);

    Py_DECREF(key_ph);
    Py_DECREF(key_cat);
    Py_DECREF(key_pid);
    Py_DECREF(key_tid);
    Py_DECREF(key_ts);
    Py_DECREF(key_dur);
    Py_DECREF(key_name);
    Py_DECREF(key_args);
    Py_DECREF(key_s);
    Py_DECREF(key_id);
    Py_DECREF(key_return_value);

    self->buffer_tail_idx = self->buffer_head_idx;
    SNAPTRACE_THREAD_PROTECT_END();
    return lst;
}

static PyObject*
tracer_dump(TracerObject* self, PyObject* args, PyObject* kw)
{
    const char* filename = NULL;
    static char* kwlist[] = {"filename", NULL};
    FILE* fptr = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kw, "s", kwlist, &filename)) {
        return NULL;
    }
    fptr = fopen(filename, "w");
    if (!fptr) {
        PyErr_Format(PyExc_ValueError, "Can't open file %s to write", filename);
        return NULL;
    }

    fprintf(fptr, "{\"traceEvents\":[");

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    struct EventNode* curr = self->buffer + self->buffer_head_idx;
    unsigned long pid = 0;
    uint8_t overflowed = ((self->buffer_tail_idx + 1) % self->buffer_size) == self->buffer_head_idx;
    struct MetadataNode* metadata_node = NULL;
    PyObject* task_dict = NULL;

    if (self->fix_pid > 0) {
        pid = self->fix_pid;
    } else {
#if _WIN32
        pid = GetCurrentProcessId();
#else
        pid = getpid();
#endif
    }

    // == Load the metadata first ==
    //    Process Name
    {
        PyObject* process_name = NULL;
        if (self->process_name) {
            process_name = Py_NewRef(self->process_name);
        } else {
            PyObject* current_process_method = PyObject_GetAttrString(multiprocessing_module, "current_process");
            if (!current_process_method) {
                perror("Failed to access multiprocessing.current_process()");
                exit(-1);
            }
            PyObject* current_process = PyObject_CallNoArgs(current_process_method);
            if (!current_process_method) {
                perror("Failed to access multiprocessing.current_process()");
                exit(-1);
            }
            process_name = PyObject_GetAttrString(current_process, "name");
            Py_DECREF(current_process_method);
            Py_DECREF(current_process);
        }

        fprintf(fptr, "{\"ph\":\"M\",\"pid\":%lu,\"tid\":%lu,\"name\":\"process_name\",\"args\":{\"name\":\"",
                pid, pid);
        fprintjsonstr(fptr, process_name);
        fprintf(fptr, "\"}},");
        Py_DECREF(process_name);
    }

    //    Thread Name
    metadata_node = self->metadata_head;
    while (metadata_node) {
        fprintf(fptr, "{\"ph\":\"M\",\"pid\":%lu,\"tid\":%lu,\"name\":\"thread_name\",\"args\":{\"name\":\"",
                pid, metadata_node->tid);
        fprintjsonstr(fptr, metadata_node->name);
        fprintf(fptr, "\"}},");
        metadata_node = metadata_node->next;
    }

    // Task Name if using LOG_ASYNC
    // We need to make up some thread id for the task
    if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
        task_dict = PyDict_New();
    }

    while (curr != self->buffer + self->buffer_tail_idx) {
        struct EventNode* node = curr;
        long long ts_long = system_ts_to_ns(node->ts);
        unsigned long tid = node->tid;

        if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
            if (curr->data.fee.asyncio_task != NULL) {
                tid = (unsigned long)(((uintptr_t)curr->data.fee.asyncio_task) & 0xffffff);
                PyObject* task_id = PyLong_FromLong(tid);
                if (!PyDict_Contains(task_dict, task_id)) {
                    PyObject* task_name = get_asyncio_task_name(curr->data.fee.asyncio_task);
                    PyDict_SetItem(task_dict, task_id, task_name);
                    Py_DECREF(task_name);
                }
                Py_DECREF(task_id);
            }
        }
        if (node->ntype != RAW_NODE) {
            // printf("%f") is about 10x slower than print("%d")
            fprintf(fptr, "{\"pid\":%lu,\"tid\":%lu,\"ts\":%lld.%03lld,", pid, tid, ts_long / 1000, ts_long % 1000);
        }

        switch (node->ntype) {
        case FEE_NODE:
            ;
            long long dur_long = dur_ts_to_ns(node->data.fee.dur);
            char ph = 'X';
            if (node->data.fee.type == PyTrace_CALL || node->data.fee.type == PyTrace_C_CALL) {
                ph = 'B';
            }
            fprintf(fptr, "\"ph\":\"%c\",\"cat\":\"fee\",\"dur\":%lld.%03lld,\"name\":\"", ph, dur_long / 1000, dur_long % 1000);
            fprintfeename(fptr, node);
            fputc('\"', fptr);

            PyObject* arg_dict = NULL;
            if (node->data.fee.args) {
                arg_dict = node->data.fee.args;
                Py_INCREF(arg_dict);
            }
            if (node->data.fee.retval) {
                if (!arg_dict) {
                    arg_dict = PyDict_New();
                }
                PyDict_SetItemString(arg_dict, "return_value", node->data.fee.retval);
            }
            if (arg_dict) {
                fprintf(fptr, ",\"args\":");
                fprintjson(fptr, arg_dict);
                Py_DECREF(arg_dict);
            }
            break;
        case INSTANT_NODE:
            fprintf(fptr, "\"ph\":\"i\",\"cat\":\"instant\",\"name\":\"");
            fprintjsonstr(fptr, node->data.instant.name);
            if (node->data.instant.args == Py_None) {
                fprintf(fptr, "\",\"s\":\"%s\"", PyUnicode_AsUTF8(node->data.instant.scope));
            } else {
                fprintf(fptr, "\",\"s\":\"%s\",\"args\":", PyUnicode_AsUTF8(node->data.instant.scope));
                fprintjson(fptr, node->data.instant.args);
            }
            break;
        case COUNTER_NODE:
            fprintf(fptr, "\"ph\":\"C\",\"name\":\"");
            fprintjsonstr(fptr, node->data.counter.name);
            fprintf(fptr, "\",\"args\":");
            fprintjson(fptr, node->data.counter.args);
            break;
        case OBJECT_NODE:
            fprintf(fptr, "\"ph\":\"");
            fprintjsonstr(fptr, node->data.object.ph);
            fprintf(fptr, "\",\"id\":\"");
            fprintjsonstr(fptr, node->data.object.id);
            fprintf(fptr, "\",\"name\":\"");
            fprintjsonstr(fptr, node->data.object.name);
            fputc('\"', fptr);
            if (!(node->data.object.args == Py_None)) {
                fprintf(fptr, ",\"args\":");
                fprintjson(fptr, node->data.object.args);
            }
            break;
        case RAW_NODE:
            // We still need to tid from node and we need the pid
            ;
            PyObject* py_pid = PyLong_FromLong(pid);
            PyObject* py_tid = PyLong_FromLong(node->tid);
            PyObject* dict = node->data.raw;

            PyDict_SetItemString(dict, "pid", py_pid);
            PyDict_SetItemString(dict, "tid", py_tid);
            fprintjson(fptr, dict);
            fputc(',', fptr);
            Py_DECREF(py_pid);
            Py_DECREF(py_tid);
            break;
        default:
            printf("Unknown Node Type!\n");
            exit(1);
        }
        if (node->ntype != RAW_NODE) {
            fputs("},", fptr);
        }
        clear_node(node);
        curr = curr + 1;
        if (curr == self->buffer + self->buffer_size) {
            curr = self->buffer;
        }
    }

    if (task_dict) {
        Py_ssize_t pos = 0;
        PyObject* key = NULL;
        PyObject* value = NULL;
        while (PyDict_Next(task_dict, &pos, &key, &value)) {
            PyObject* tid_repr = PyObject_Repr(key);
            fprintf(fptr, "{\"ph\":\"M\",\"pid\":%lu,\"tid\":%s,\"name\":\"thread_name\",\"args\":{\"name\":\"",
                    pid, PyUnicode_AsUTF8(tid_repr));
            fprintjsonstr(fptr, value);
            fprintf(fptr, "\"}},");
            Py_DECREF(tid_repr);
        }
        Py_DECREF(task_dict);
    }

    self->buffer_tail_idx = self->buffer_head_idx;
    fseek(fptr, -1, SEEK_CUR);
    fprintf(fptr, "], \"viztracer_metadata\": {\"overflow\":%s", overflowed? "true": "false");

    if (self->sync_marker > 0)
    {
        long long ts_sync_marker = system_ts_to_ns(self->sync_marker);
        fprintf(fptr, ",\"sync_marker\":%lld.%03lld", ts_sync_marker / 1000, ts_sync_marker % 1000);
    }

    fprintf(fptr, "}}");
    fclose(fptr);
    SNAPTRACE_THREAD_PROTECT_END();
    Py_RETURN_NONE;
}

static PyObject*
tracer_clear(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    struct EventNode* curr = self->buffer + self->buffer_head_idx;
    while (curr != self->buffer + self->buffer_tail_idx) {
        struct EventNode* node = curr;
        clear_node(node);
        curr = curr + 1;
        if (curr == self->buffer + self->buffer_size) {
            curr = self->buffer;
        }
    }
    self->buffer_tail_idx = self->buffer_head_idx;
    SNAPTRACE_THREAD_PROTECT_END();

    Py_RETURN_NONE;
}

static PyObject* 
tracer_setpid(TracerObject* self, PyObject* args)
{
    long input_pid = -1;
    if (!PyArg_ParseTuple(args, "|l", &input_pid)) {
        printf("Parsing error on setpid\n");
    }

    if (input_pid >= 0) {
        self->fix_pid = input_pid;
    } else {
#if _WIN32
        self->fix_pid = GetCurrentProcessId();
#else
        self->fix_pid = getpid();
#endif
    }

    Py_RETURN_NONE;
}

static PyObject*
tracer_getts(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    int64_t ts = get_ts();
    double us = system_ts_to_us(ts);

    return PyFloat_FromDouble(us);
}

static PyObject*
tracer_getbasetime(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    return PyLong_FromLongLong(get_base_time_ns());
}

static PyObject*
tracer_resetstack(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    struct ThreadInfo* info = get_thread_info(self);
    if (!info) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        return NULL;
    }

    info->curr_stack_depth = 0;
    info->ignore_stack_depth = 0;

    struct FunctionNode* stack_top = info->stack_top;
    clear_stack(&stack_top);
    info->stack_top = stack_top;

    Py_RETURN_NONE;
}

static PyObject*
tracer_addinstant(TracerObject* self, PyObject* args, PyObject* kw)
{
    PyObject* name = NULL;
    PyObject* instant_args = NULL;
    PyObject* scope = NULL;
    struct EventNode* node = NULL;
    static char* kwlist[] = {"name", "args", "scope", NULL};
    const char* allowed_scope[] = {"g", "p", "t"};

    int guarded = 0;
    struct ThreadInfo* info = add_enter(self, &guarded);
    if (!info) {
        if (PyErr_Occurred()) {
            return NULL;
        }
        Py_RETURN_NONE;
    }

    if (!PyArg_ParseTupleAndKeywords(args, kw, "O|OO", kwlist,
                                     &name, &instant_args, &scope)) {
        python_exit(info, guarded);
        return NULL;
    }

    if (!instant_args) {
        instant_args = Py_None;
    }

    if (!scope) {
        scope = PyUnicode_FromString("g");
    } else {
        if (!PyUnicode_CheckExact(scope)) {
            PyErr_SetString(PyExc_TypeError, "Scope must be a string");
            python_exit(info, guarded);
            return NULL;
        }
        for (int i = 0; i < 3; i++) {
            if (PyUnicode_CompareWithASCIIString(scope, allowed_scope[i]) == 0) {
                break;
            }
            if (i == 2) {
                PyErr_SetString(PyExc_ValueError, "Scope must be one of 'g', 'p', 't'");
                python_exit(info, guarded);
                return NULL;
            }
        }
        Py_INCREF(scope);
    }

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    node = get_next_node_unlocked(self);
    node->ntype = INSTANT_NODE;
    node->tid = info->tid;
    node->ts = get_ts();
    node->data.instant.name = Py_NewRef(name);
    node->data.instant.args = Py_NewRef(instant_args);
    node->data.instant.scope = scope;
    SNAPTRACE_THREAD_PROTECT_END();

    python_exit(info, guarded);
    Py_RETURN_NONE;
}

static PyObject*
tracer_addfunctionarg(TracerObject* self, PyObject* args, PyObject* kw)
{
    PyObject* key = NULL;
    PyObject* value = NULL;
    static char* kwlist[] = {"key", "value", NULL};

    int guarded = 0;
    struct ThreadInfo* info = add_enter(self, &guarded);
    if (!info) {
        if (PyErr_Occurred()) {
            return NULL;
        }
        Py_RETURN_NONE;
    }

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OO", kwlist, &key, &value)) {
        python_exit(info, guarded);
        return NULL;
    }

    struct FunctionNode* fnode = info->stack_top;
    if (!fnode->args) {
        fnode->args = PyDict_New();
    }

    PyDict_SetItem(fnode->args, key, value);

    python_exit(info, guarded);
    Py_RETURN_NONE;
}

static PyObject*
tracer_addcounter(TracerObject* self, PyObject* args, PyObject* kw)
{
    PyObject* name = NULL;
    PyObject* counter_args = NULL;
    static char* kwlist[] = {"name", "args", NULL};
    struct EventNode* node = NULL;

    int guarded = 0;
    struct ThreadInfo* info = add_enter(self, &guarded);
    if (!info) {
        if (PyErr_Occurred()) {
            return NULL;
        }
        Py_RETURN_NONE;
    }

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OO", kwlist,
                                     &name, &counter_args)) {
        python_exit(info, guarded);
        return NULL;
    }

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    node = get_next_node_unlocked(self);
    node->ntype = COUNTER_NODE;
    node->tid = info->tid;
    node->ts = get_ts();
    node->data.counter.name = Py_NewRef(name);
    node->data.counter.args = Py_NewRef(counter_args);
    SNAPTRACE_THREAD_PROTECT_END();

    python_exit(info, guarded);
    Py_RETURN_NONE;
}

static PyObject*
tracer_addobject(TracerObject* self, PyObject* args, PyObject* kw)
{
    PyObject* ph = NULL;
    PyObject* id = NULL;
    PyObject* name = NULL;
    PyObject* object_args = NULL;
    static char* kwlist[] = {"ph", "obj_id", "name", "args", NULL};
    struct EventNode* node = NULL;

    int guarded = 0;
    struct ThreadInfo* info = add_enter(self, &guarded);
    if (!info) {
        if (PyErr_Occurred()) {
            return NULL;
        }
        Py_RETURN_NONE;
    }

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OOO|O", kwlist,
                                     &ph, &id, &name, &object_args)) {
        python_exit(info, guarded);
        return NULL;
    }

    if (!object_args) {
        object_args = Py_None;
    }

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    node = get_next_node_unlocked(self);
    node->ntype = OBJECT_NODE;
    node->tid = info->tid;
    node->ts = get_ts();
    node->data.object.ph = Py_NewRef(ph);
    node->data.object.id = Py_NewRef(id);
    node->data.object.name = Py_NewRef(name);
    node->data.object.args = Py_NewRef(object_args);
    SNAPTRACE_THREAD_PROTECT_END();

    python_exit(info, guarded);
    Py_RETURN_NONE;
}

static PyObject*
tracer_addraw(TracerObject* self, PyObject* args, PyObject* kw)
{
    PyObject* raw = NULL;
    static char* kwlist[] = {"raw", NULL};
    struct EventNode* node = NULL;

    // Unlike the other add_* APIs, add_raw records even when the tracer is
    // not collecting -- log_sparse injects events into a tracer that was
    // never started -- so it cannot be drained by stop() and instead fills
    // the node under the critical section, serialized with the walkers.
    if (!PyArg_ParseTupleAndKeywords(args, kw, "O", kwlist, &raw)) {
        return NULL;
    }

    struct ThreadInfo* info = get_thread_info(self);
    if (!info) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        return NULL;
    }

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    node = get_next_node_unlocked(self);
    node->tid = info->tid;
    node->ntype = RAW_NODE;
    node->data.raw = Py_NewRef(raw);
    SNAPTRACE_THREAD_PROTECT_END();

    Py_RETURN_NONE;
}

static PyObject*
tracer_setignorestackcounter(TracerObject* self, PyObject* value)
{
    int current_value = 0;

    if (!PyLong_Check(value)) {
        PyErr_SetString(PyExc_TypeError, "value must be an integer");
        return NULL;
    }

    struct ThreadInfo* info = get_thread_info(self);

    if (!info) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        return NULL;
    }

    current_value = info->ignore_stack_depth;
    // +1 to compensate for this call so when it returns, the value is correct
    info->ignore_stack_depth = PyLong_AsLong(value) + 1;

    // -1 is the actual ignore stack depth before this call
    return Py_BuildValue("i", current_value - 1);
}

static PyObject*
tracer_getfunctionarg(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    struct ThreadInfo* info = get_thread_info(self);

    if (!info) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        return NULL;
    }

    struct FunctionNode* fnode = info->stack_top;
    PyObject* args = NULL;
    // flush_unfinished() holds the mutex while it clears the stack nodes
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    if (fnode->args) {
        args = Py_NewRef(fnode->args);
    }
    SNAPTRACE_THREAD_PROTECT_END();
    if (!args) {
        Py_RETURN_NONE;
    }
    return args;
}

static PyObject*
tracer_set_sync_marker(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (self->sync_marker != 0)
    {
        PyErr_WarnFormat(PyExc_RuntimeWarning, 1, "Synchronization marker already set");
    }
    self->sync_marker = get_ts();
    Py_RETURN_NONE;
}

static PyObject*
tracer_get_sync_marker(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (self->sync_marker == 0)
    {
        Py_RETURN_NONE;
    }

    double ts_sync_marker = system_ts_to_us(self->sync_marker);
    return PyFloat_FromDouble(ts_sync_marker);
}

static PyMethodDef Tracer_methods[] = {
    {"threadtracefunc", (PyCFunction)tracer_threadtracefunc, METH_VARARGS, "trace function"},
    {"start", (PyCFunction)tracer_start, METH_NOARGS, "start profiling"},
    {"stop", (PyCFunction)tracer_stop, METH_O, "stop profiling"},
    {"load", (PyCFunction)tracer_load, METH_NOARGS, "load buffer"},
    {"dump", (PyCFunction)tracer_dump, METH_VARARGS|METH_KEYWORDS, "dump buffer to file"},
    {"clear", (PyCFunction)tracer_clear, METH_NOARGS, "clear buffer"},
    {"setpid", (PyCFunction)tracer_setpid, METH_VARARGS, "set fixed pid"},
    {"add_instant", (PyCFunction)tracer_addinstant, METH_VARARGS|METH_KEYWORDS, "add instant event"},
    {"add_counter", (PyCFunction)tracer_addcounter, METH_VARARGS|METH_KEYWORDS, "add counter event"},
    {"add_object", (PyCFunction)tracer_addobject, METH_VARARGS|METH_KEYWORDS, "add object event"},
    {"add_raw", (PyCFunction)tracer_addraw, METH_VARARGS|METH_KEYWORDS, "add raw event"},
    {"add_func_args", (PyCFunction)tracer_addfunctionarg, METH_VARARGS|METH_KEYWORDS, "add function arg"},
    {"get_func_args", (PyCFunction)tracer_getfunctionarg, METH_NOARGS, "get current function arg"},
    {"getts", (PyCFunction)tracer_getts, METH_NOARGS, "get timestamp"},
    {"get_base_time", (PyCFunction)tracer_getbasetime, METH_NOARGS, "get base time in nanoseconds"},
    {"reset_stack", (PyCFunction)tracer_resetstack, METH_NOARGS, "reset stack"},
    {"pause", (PyCFunction)tracer_pause, METH_NOARGS, "pause profiling"},
    {"resume", (PyCFunction)tracer_resume, METH_NOARGS, "resume profiling"},
    {"setignorestackcounter", (PyCFunction)tracer_setignorestackcounter, METH_O, "reset ignore stack depth"},
    {"set_sync_marker", (PyCFunction)tracer_set_sync_marker, METH_NOARGS, "set current timestamp to synchronization marker"},
    {"get_sync_marker", (PyCFunction)tracer_get_sync_marker, METH_NOARGS, "get synchronization marker or None if not set"},
    {NULL, NULL, 0, NULL}
};

// ===========================================================================
// snaptrace.Tracer internals
// ===========================================================================

static PyObject* 
Tracer_New(PyTypeObject* type, PyObject* args, PyObject* kwargs)
{
    TracerObject* self = (TracerObject*) type->tp_alloc(type, 0);
    if (self) {
        self->collecting = 0;
        self->fix_pid = 0;
        self->total_entries = 0;
        self->check_flags = 0;
        self->verbose = 0;
        self->lib_file_path = NULL;
        self->lib_file_path_len = 0;
        self->max_stack_depth = 0;
        self->include_files = NULL;
        self->exclude_files = NULL;
        self->min_duration = 0;
        self->buffer = NULL;
        self->buffer_head_idx = 0;
        self->buffer_tail_idx = 0;
        self->sync_marker = 0;
        self->metadata_head = NULL;
    }

    return (PyObject*) self;
}

static int
Tracer_Init(TracerObject* self, PyObject* args, PyObject* kwargs)
{
    long tracer_entries = 0;
    if (!PyArg_ParseTuple(args, "l", &tracer_entries)) {
        PyErr_SetString(PyExc_TypeError, "You need to specify buffer size when initializing Tracer");
        return -1;
    }

    if (tracer_entries <= 0) {
        PyErr_SetString(PyExc_ValueError, "tracer_entries must be a positive integer");
        return -1;
    }

    // We need an extra slot for circular buffer
    self->buffer_size = tracer_entries + 1;
    self->buffer = (struct EventNode*) PyMem_Calloc(self->buffer_size, sizeof(struct EventNode));
    if (!self->buffer) {
        PyErr_NoMemory();
        return -1;
    }

#if _WIN32
    if ((self->dwTlsIndex = TlsAlloc()) == TLS_OUT_OF_INDEXES) {
        printf("Error on TLS!\n");
        exit(-1);
    }
#else
    if (pthread_key_create(&self->thread_key, snaptrace_threaddestructor)) {
        perror("Failed to create Tss_Key");
        exit(-1);
    }
#endif

    return 0;
}

static void
Tracer_dealloc(TracerObject* self)
{
    tracer_clear(self, NULL);
    if (self->lib_file_path) {
        PyMem_FREE(self->lib_file_path);
    }
    Py_XDECREF(self->include_files);
    Py_XDECREF(self->exclude_files);
    PyMem_FREE(self->buffer);

    struct MetadataNode* node = self->metadata_head;
    struct MetadataNode* prev = NULL;
    while (node) {
        prev = node;
        Py_CLEAR(node->name);
        node = node->next;
        PyMem_FREE(prev);
    }

    Py_TYPE(self)->tp_free((PyObject*) self);
}

// ================================================================
// snaptrace.Tracer Definition
// ================================================================

// We define getsetters in another file
extern PyGetSetDef Tracer_getsetters[];

static PyTypeObject TracerType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "snaptrace.Tracer",
    .tp_doc = "Tracer",
    .tp_basicsize = sizeof(TracerObject),
    .tp_itemsize = 0,
    .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE,
    .tp_new = Tracer_New,
    .tp_init = (initproc) Tracer_Init,
    .tp_dealloc = (destructor) Tracer_dealloc,
    .tp_methods = Tracer_methods,
    .tp_getset = Tracer_getsetters,
};

// ================================================================
// snaptrace Module Functions
// ================================================================

void
snaptrace_free(void* Py_UNUSED(unused)) {
    quicktime_free();
    Py_CLEAR(threading_module);
    Py_CLEAR(multiprocessing_module);
    Py_CLEAR(asyncio_module);
    Py_CLEAR(asyncio_tasks_module);
    Py_CLEAR(curr_task_getters[0]);
    Py_CLEAR(trio_lowlevel_module);
    Py_CLEAR(curr_task_getters[1]);
    Py_CLEAR(json_module);
    Py_CLEAR(sys_module);
}

// ================================================================
// snaptrace Module Definition
// ================================================================

static struct PyModuleDef snaptracemodule = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "viztracer.snaptrace",
    .m_size = -1,
    .m_free = snaptrace_free,
};

// ================================================================
// Python Interface
// ================================================================

PyMODINIT_FUNC
PyInit_snaptrace(void) 
{
    // Tracer Module
    PyObject* m = NULL;

    if (PyType_Ready(&TracerType) < 0) {
        return NULL;
    }

    MonitoringCallbackType.tp_call = PyVectorcall_Call;
    if (PyType_Ready(&MonitoringCallbackType) < 0) {
        return NULL;
    }

    m = PyModule_Create(&snaptracemodule);

    if (!m) {
        return NULL;
    }

#ifdef Py_GIL_DISABLED
    PyUnstable_Module_SetGIL(m, Py_MOD_GIL_NOT_USED);
#endif
#if !defined(_WIN32)
    pthread_atfork(NULL, NULL, snaptrace_atfork_child);
#endif

    Py_INCREF(&TracerType);
    if (PyModule_AddObject(m, "Tracer", (PyObject*) &TracerType) < 0) {
        Py_DECREF(&TracerType);
        Py_DECREF(m);
        return NULL;
    }

    threading_module = PyImport_ImportModule("threading");
    multiprocessing_module = PyImport_ImportModule("multiprocessing");
    if ((trio_module = PyImport_ImportModule("trio"))) {
        trio_lowlevel_module = PyImport_AddModule("trio.lowlevel");
        curr_task_getters[1] = PyObject_GetAttrString(trio_lowlevel_module, "current_task");
    } else {
        PyErr_Clear();
    }
    json_module = PyImport_ImportModule("json");

#if PY_VERSION_HEX >= 0x030C0000
    sys_module = PyImport_ImportModule("sys");
    PyObject* monitoring = PyObject_GetAttrString(sys_module, "monitoring");
    sys_monitoring_missing = PyObject_GetAttrString(monitoring, "MISSING");
    Py_DECREF(monitoring);
#endif

    quicktime_init();

    return m;
}
