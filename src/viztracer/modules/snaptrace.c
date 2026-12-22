// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <signal.h>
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
#include "eventnode.h"
#include "dump.h"


TracerObject* curr_tracer = NULL;
PyObject* threading_module = NULL;
PyObject* json_module = NULL;
PyObject* asyncio_module = NULL;
PyObject* asyncio_tasks_module = NULL;
PyObject* trio_module = NULL;
PyObject* trio_lowlevel_module = NULL;
PyObject* sys_module = NULL;
PyObject* sys_monitoring_missing = NULL;

PyObject* curr_task_getters[2] = {0};

#ifdef Py_GIL_DISABLED
PyMutex snaptrace_mutex = {0};
#endif

// The thread in a method that controls a tracer, see tracer_control_enter()
static uintptr_t control_owner = 0;
static int control_depth = 0;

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

// target and prefix has to be NULL-terminated
static inline int startswith(const char* target, const char* prefix)
{
    size_t len = strlen(prefix);
    return strncmp(target, prefix, len) == 0;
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

// The writers fill the node after releasing the mutex. Another writer can
// only take the same node if the whole buffer wraps during the fill, which
// takes a tiny buffer and busy threads.
//
// When the buffer is full, the oldest node is dropped. It's the next node to
// be taken, so it's emptied before its references are released: a dealloc can
// run Python code, or block and suspend the critical section, and the next
// writer can take the node then.
static inline struct EventNode*
get_next_node(TracerObject* self)
{
    struct EventNode* node = NULL;

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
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
        struct EventNode* oldest = self->buffer + self->buffer_tail_idx;
        struct EventNode dropped = *oldest;
        // The next writer doesn't set every field of the node
        memset(&oldest->data, 0, sizeof(oldest->data));
        clear_node(&dropped);
    } else {
        self->total_entries += 1;
    }
    SNAPTRACE_THREAD_PROTECT_END();

    return node;
}

static void
clear_repr_error(void)
{
    // A signal handler can raise in the repr. We can't raise from the tracer,
    // so trip the signal again to raise it when the program resumes.
    if (PyErr_ExceptionMatches(PyExc_KeyboardInterrupt)) {
        PyErr_SetInterruptEx(SIGINT);
    } else if (PyErr_ExceptionMatches(PyExc_SystemExit)) {
        PyErr_SetInterruptEx(SIGTERM);
    }
    PyErr_Clear();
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
            clear_repr_error();
            repr = PyUnicode_FromString("Not Displayable");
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

// Return the thread info of the current thread, or NULL if it has none yet
static inline struct ThreadInfo*
find_thread_info(TracerObject* self)
{
#if _WIN32
    return TlsGetValue(self->dwTlsIndex);
#else
    return pthread_getspecific(self->thread_key);
#endif
}

static inline struct ThreadInfo*
get_thread_info(TracerObject* self)
{
    // self is non-NULL value
    struct ThreadInfo* info = find_thread_info(self);
    if (!info) {
        info = snaptrace_createthreadinfo(self);
    }
    return info;
}

// Detach info from its tracer and free what it owns, except the struct itself.
// Call with the GIL and snaptrace_mutex held. Everything is taken out of info
// before anything is freed: freeing a Python object can run arbitrary code and
// let other threads in, and they must not find a half-freed info. Calling it
// again on the same info does nothing.
static void
snaptrace_releasethreadinfo(struct ThreadInfo* info)
{
    struct FunctionNode* node = info->stack_top;
    PyObject* curr_task = info->curr_task;
    PyObject* curr_task_frame = (PyObject*)info->curr_task_frame;

    if (info->metadata_node) {
        info->metadata_node->thread_info = NULL;
        info->metadata_node = NULL;
    }
    info->stack_top = NULL;
    info->curr_task = NULL;
    info->curr_task_frame = NULL;

    if (node) {
        while (node->prev) {
            node = node->prev;
        }
    }
    while (node) {
        struct FunctionNode* next = node->next;
        Py_XDECREF(node->args);
        Py_XDECREF(node->func);
        PyMem_FREE(node);
        node = next;
    }
    Py_XDECREF(curr_task);
    Py_XDECREF(curr_task_frame);
}

static void
snaptrace_threaddestructor(void* key) {
    struct ThreadInfo* info = key;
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
        snaptrace_releasethreadinfo(info);
        PyMem_FREE(info);
        SNAPTRACE_THREAD_PROTECT_END();
        PyGILState_Release(state);
    }
}

// =============================================================================
// stop() vs. writers
// =============================================================================

// The writers, the tracing callbacks, add_*() and get_func_args(), raise their
// thread's writing flag for their whole duration, and only touch the trace
// data if collecting is still set after raising it. stop() clears collecting
// and waits for the other threads' flags to drop before it flushes the stacks,
// and load(), dump(), clear(), reset_stack() and the setters need
// collecting == 0, so nothing walks, frees or changes what a writer uses.
//
// The callbacks can run Python code, like the repr of an argument, which can
// release the GIL. That code runs with its thread's flag raised, so it can't
// control the tracer, as stop() would wait for itself. Its add_*() calls are
// ignored, and pause() and resume() do nothing, as CPython doesn't call the
// callbacks there anyway.
//
// The checks of collecting before and after raising the flag both matter. The
// first one keeps writers arriving during stop() from making it wait. The
// second one catches a stop() that cleared collecting after the first check,
// but scanned the flags before this one was raised. Without the GIL, both sides
// use seq_cst atomics, so either the second check sees collecting == 0, or
// stop() sees the raised flag.

#ifdef Py_GIL_DISABLED
#define LOAD_FLAG(flag) _Py_atomic_load_int(&(flag))
#define STORE_FLAG(flag, value) _Py_atomic_store_int(&(flag), (value))
#define RAISE_FLAG(flag) _Py_atomic_store_int(&(flag), 1)
#define LOWER_FLAG(flag) _Py_atomic_store_int_release(&(flag), 0)
#else
#define LOAD_FLAG(flag) (flag)
#define STORE_FLAG(flag, value) ((flag) = (value))
#define RAISE_FLAG(flag) ((flag) = 1)
#define LOWER_FLAG(flag) ((flag) = 0)
#endif

// Return 1 and the thread info if the writer can write, 0 if it should skip
// the event, and -1 on error. CPython doesn't call the callbacks while one
// runs, so only the add_*() methods check if they run in another writer. A
// callback can still run in an add_*() call, from a finalizer or __eq__(),
// and lower the flag early. add_func_args() keeps its dict alive for that,
// the others only run Python code when the buffer wraps.
static inline int
writer_enter(TracerObject* self, struct ThreadInfo** info_out, int check_nested)
{
    if (!is_collecting(self)) {
        return 0;
    }
    struct ThreadInfo* info = get_thread_info(self);
    if (!info) {
        if (!PyErr_Occurred()) {
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        }
        return -1;
    }
    if (check_nested && info->writing) {
        // Code run by the tracer
        return 0;
    }
    RAISE_FLAG(info->writing);
    if (!is_collecting(self)) {
        LOWER_FLAG(info->writing);
        return 0;
    }
    *info_out = info;
    return 1;
}

static inline void
writer_exit(struct ThreadInfo* info)
{
    LOWER_FLAG(info->writing);
}

// Whether the current thread runs code for the tracer, like a __repr__
static inline int
in_tracer_code(TracerObject* self)
{
    struct ThreadInfo* info = find_thread_info(self);
    return info && info->writing;
}

// Methods that control the tracer call this first
static int
check_control(TracerObject* self)
{
    if (in_tracer_code(self)) {
        PyErr_SetString(PyExc_RuntimeError,
            "VizTracer can't be controlled from code run by the tracer, like a __repr__");
        return -1;
    }
    return 0;
}

// Return -1 if a signal handler raised while waiting. The tracer is left as
// it was then, a writer may still be writing
static int
stop_collecting(TracerObject* self)
{
    int collecting = is_collecting(self);
    int busy = 1;

    set_collecting(self, 0);

    while (busy) {
        busy = 0;
        // The mutex keeps the thread infos from being freed while we read them
        SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
        struct MetadataNode* node = self->metadata_head;
        while (node) {
            struct ThreadInfo* info = node->thread_info;
            if (info && LOAD_FLAG(info->writing)) {
                busy = 1;
                break;
            }
            node = node->next;
        }
        SNAPTRACE_THREAD_PROTECT_END();
        if (busy) {
            // Detach, as the writer may need the GIL or a stop-the-world
            Py_BEGIN_ALLOW_THREADS
            // Let a thread preempted in a writer run and clear its flag.
#if _WIN32
            SwitchToThread();
#else
            sched_yield();
#endif
            Py_END_ALLOW_THREADS
            // The writer can wait for this thread, let Ctrl-C end the wait
            if (PyErr_CheckSignals() < 0) {
                set_collecting(self, collecting);
                return -1;
            }
        }
    }
    return 0;
}

#if !defined(_WIN32)
static void
snaptrace_atfork_child(void)
{
    // Only the forking thread survives a fork. Other threads can be in a
    // writer at fork time, and they would never lower their flags in the
    // child. Without the GIL, another thread may also hold snaptrace_mutex at
    // fork time, and the child would wait on it forever.
#ifdef Py_GIL_DISABLED
    snaptrace_mutex = (PyMutex){0};
#endif
    // The forking thread keeps controlling the tracer, like in fork_save()
    if (control_owner != (uintptr_t)PyThread_get_thread_ident()) {
        control_owner = 0;
        control_depth = 0;
    }
    if (curr_tracer) {
        struct MetadataNode* node = curr_tracer->metadata_head;
        while (node) {
            if (node->thread_info) {
                node->thread_info->writing = 0;
            }
            node = node->next;
        }
    }
}
#endif

// =============================================================================
// Tracing function, triggered when FEE
// =============================================================================

// Whether the callbacks counted this C call of the tracer's own methods in the
// stack depths, they uncount it when it returns
static inline int
own_c_call_counted(TracerObject* self)
{
    return !CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_C_FUNCTION);
}

// This function is called before we actually start tracing.
// Check if we should trace based on all the flags
//   * 0: Not trace
//   * 1: Trace
static int
prepare_before_trace(TracerObject* self, int is_call, struct ThreadInfo* info) {

    if (info->paused) {
        return 0;
    }

    if (info->ignore_stack_depth > 0) {
        return 0;
    }

    if (CHECK_FLAG(self->check_flags, SNAPTRACE_MAX_STACK_DEPTH | SNAPTRACE_LOG_ONLY)) {
        int max_stack_depth = self->max_stack_depth;
        if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ONLY) &&
                (!CHECK_FLAG(self->check_flags, SNAPTRACE_MAX_STACK_DEPTH) ||
                 info->log_only_depth < max_stack_depth)) {
            max_stack_depth = info->log_only_depth;
        }
        if (is_call) {
            if (info->curr_stack_depth >= max_stack_depth) {
                return 0;
            }
        } else {
            if (info->curr_stack_depth > 0) {
                if (info->curr_stack_depth > max_stack_depth) {
                    return 0;
                }
            }
        }
    }

    return 1;
}

static int
tracer_pycall_callback(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code)
{
    if (!prepare_before_trace(self, 1, info)) {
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
        log_func_args(info->stack_top, PyEval_GetFrame(), self->log_func_repr);
    }

    info->curr_stack_depth += 1;

    return 0;

cleanup_ignore:

    info->ignore_stack_depth += 1;
    info->curr_stack_depth += 1;

    return 0;
}

static int
tracer_ccall_callback(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code, PyObject* arg)
{
    if (!prepare_before_trace(self, 1, info)) {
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

    info->ignore_stack_depth += 1;
    info->curr_stack_depth += 1;

    return 0;
}

static int
tracer_pyreturn_callback(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code, PyObject* arg)
{
    if (!prepare_before_trace(self, 0, info)) {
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
                set_collecting(self, 0);
                PyErr_WarnEx(PyExc_RuntimeWarning,
                    "VizTracer: Unexpected function return, tracing is stopped", 1);
                return 0;
            }

            PyObject* retval = NULL;
            // arg is NULL if the function exits with an exception
            if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_RETURN_VALUE) && arg) {
                if (self->log_func_repr) {
                    retval = PyObject_CallOneArg(self->log_func_repr, arg);
                } else {
                    retval = PyObject_Repr(arg);
                }
                if (!retval) {
                    clear_repr_error();
                    retval = PyUnicode_FromString("Not Displayable");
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

    if (info->curr_stack_depth > 0) {
        info->curr_stack_depth -= 1;
    }

    if (info->ignore_stack_depth > 0) {
        info->ignore_stack_depth -= 1;
    }

    return 0;
}

static int
tracer_creturn_callback(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code, PyObject* arg)
{
    if (!prepare_before_trace(self, 0, info)) {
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
                set_collecting(self, 0);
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

    if (info->curr_stack_depth > 0) {
        info->curr_stack_depth -= 1;
    }

    if (info->ignore_stack_depth > 0) {
        info->ignore_stack_depth -= 1;
    }

    return 0;
}

// sys.setprofile mechanism

static int
tracer_tracefunc(PyObject* obj, PyFrameObject* frame, int what, PyObject* arg)
{
    TracerObject* self = (TracerObject*) obj;
    struct ThreadInfo* info = NULL;
    int ret = 0;
    
    if (CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_C_FUNCTION) &&
            (what == PyTrace_C_CALL || what == PyTrace_C_RETURN || what == PyTrace_C_EXCEPTION)) {
        return 0;
    }

    int entered = writer_enter(self, &info, 0);
    if (entered <= 0) {
        return entered;
    }

    PyCodeObject* code = PyFrame_GetCode(frame);

    switch (what) {
    case PyTrace_CALL:
        ret = tracer_pycall_callback(self, info, code);
        break;
    case PyTrace_C_CALL:
        ret = tracer_ccall_callback(self, info, code, arg);
        break;
    case PyTrace_RETURN:
        ret = tracer_pyreturn_callback(self, info, code, arg);
        break;
    case PyTrace_C_RETURN:
    case PyTrace_C_EXCEPTION:
        ret = tracer_creturn_callback(self, info, code, arg);
        break;
    default:
        break;
    }

    Py_DECREF(code);
    writer_exit(info);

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
    int entered = writer_enter(self, &info, 0);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    PyCodeObject* code = (PyCodeObject*)args[0];
    int ret = tracer_pycall_callback(self, info, code);
    writer_exit(info);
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
    int entered = writer_enter(self, &info, 0);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    int ret = tracer_pyreturn_callback(self, info, code, arg);
    writer_exit(info);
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
    int entered = writer_enter(self, &info, 0);
    if (entered <= 0) {
        Py_DECREF(cfunc);
        if (entered < 0) {
            return NULL;
        }
        Py_RETURN_NONE;
    }
    int ret = tracer_ccall_callback(self, info, code, cfunc);
    writer_exit(info);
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
    int entered = writer_enter(self, &info, 0);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    int ret = tracer_creturn_callback(self, info, code, args[2]);
    writer_exit(info);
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

// stop_collecting() has stopped the writers. The mutex keeps an exiting
// thread from freeing its thread info during the flush.
static void
tracer__flush_unfinished(TracerObject* self, int flush_as_finish)
{
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);

    struct MetadataNode* meta_node = self->metadata_head;
    while(meta_node) {
        struct ThreadInfo* info = meta_node->thread_info;

        if (info == NULL) {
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
            struct EventNode* fee_node = get_next_node(self);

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
        // The stack depths don't match the @log_only calls anymore
        info->log_only_depth = 0;
        meta_node = meta_node->next;
        Py_XDECREF(curr_task);
        Py_XDECREF(curr_task_frame);
    }

    SNAPTRACE_THREAD_PROTECT_END();
}

// Make self the active tracer, stop() makes it inactive again. Only one
// tracer can be active
static int
claim_tracer(TracerObject* self)
{
    if (check_control(self) < 0) {
        return -1;
    }

    int busy = 0;
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    if (curr_tracer && curr_tracer != self) {
        busy = 1;
    } else {
        curr_tracer = self;
    }
    SNAPTRACE_THREAD_PROTECT_END();
    if (busy) {
        PyErr_SetString(PyExc_RuntimeError,
            "Another VizTracer is already tracing; use viztracer.get_tracer() to log to it");
        return -1;
    }
    return 0;
}

static PyObject*
tracer_claim(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (claim_tracer(self) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
tracer_start(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (claim_tracer(self) < 0) {
        return NULL;
    }
    set_collecting(self, 1);
    STORE_FLAG(self->tracing_calls, 1);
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

// log_sparse only collects the events of the decorated functions, so it
// doesn't trace the calls
static PyObject*
tracer_start_sparse(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (claim_tracer(self) < 0) {
        return NULL;
    }
    set_collecting(self, 1);
    Py_RETURN_NONE;
}

// VizTracer runs its methods that control a tracer, like start() and save(),
// between these two calls. Only one thread at a time can be in such a method,
// but that thread can call others from it, like save() calling stop(). Being
// methods of the tracer, the calls are never traced themselves, even right
// after start()
static PyObject*
tracer_control_enter(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (check_control(self) < 0) {
        return NULL;
    }

    uintptr_t ident = (uintptr_t)PyThread_get_thread_ident();
    // owner is the controlling thread before this call, 0 if there was none
    uintptr_t owner = 0;
#ifdef Py_GIL_DISABLED
    _Py_atomic_compare_exchange_uintptr(&control_owner, &owner, ident);
#else
    owner = control_owner;
    if (owner == 0) {
        control_owner = ident;
    }
#endif
    if (owner != 0 && owner != ident) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer is being controlled by another thread");
        return NULL;
    }
    control_depth += 1;
    Py_RETURN_NONE;
}

static PyObject*
tracer_control_exit(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    control_depth -= 1;
    if (control_depth == 0) {
#ifdef Py_GIL_DISABLED
        _Py_atomic_store_uintptr_release(&control_owner, 0);
#else
        control_owner = 0;
#endif
    }
    Py_RETURN_NONE;
}

static PyObject*
tracer_stop(TracerObject* self, PyObject* stop_option)
{
    if (check_control(self) < 0) {
        return NULL;
    }

    if (self) {
        struct ThreadInfo* info = get_thread_info(self);
        if (!info) {
            set_collecting(self, 0);
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
            return NULL;
        }
        if (stop_collecting(self) < 0) {
            return NULL;
        }

        if (PyUnicode_CheckExact(stop_option) &&
                strcmp(PyUnicode_AsUTF8(stop_option), "flush_as_finish") == 0) {
            tracer__flush_unfinished(self, 1);
        } else {
            tracer__flush_unfinished(self, 0);
        }
        info->curr_stack_depth = 0;
        info->ignore_stack_depth = 0;
        info->log_only_depth = 0;
        info->paused = 0;
    }

    // Only the stop() that makes the tracer inactive turns off the tracing
    int active = 0;
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    if (curr_tracer == self) {
        curr_tracer = NULL;
        active = 1;
    }
    SNAPTRACE_THREAD_PROTECT_END();
    if (!active) {
        Py_RETURN_NONE;
    }
    STORE_FLAG(self->tracing_calls, 0);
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
    if (in_tracer_code(self)) {
        Py_RETURN_FALSE;
    }

    if (is_collecting(self) && LOAD_FLAG(self->tracing_calls)) {
        struct ThreadInfo* info = get_thread_info((TracerObject*)self);
        if (!info) {
            set_collecting(self, 0);
            PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
            return NULL;
        }

        if (!info->paused) {
            // The tracing stops before this call returns, so uncount it
            info->ignore_stack_depth -= own_c_call_counted(self);
            info->curr_stack_depth -= own_c_call_counted(self);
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
    if (in_tracer_code(self)) {
        Py_RETURN_NONE;
    }

    if (is_collecting(self) && LOAD_FLAG(self->tracing_calls)) {
        struct ThreadInfo* info = get_thread_info(self);
        if (!info) {
            set_collecting(self, 0);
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

// load(), dump() and clear() walk the buffer, which the writers fill
int
check_stopped(TracerObject* self)
{
    if (check_control(self) < 0) {
        return -1;
    }
    if (is_collecting(self)) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer needs to be stopped to access its buffer");
        return -1;
    }
    return 0;
}

// load() returns the trace events as a list of dicts. The caller passes the
// pid and the process name. dump() writes the same events; this stays until
// the C load() is gone.
static PyObject*
tracer_load(TracerObject* self, PyObject* args, PyObject* kw)
{
    static char* kwlist[] = {"pid", "process_name", NULL};
    PyObject* lst = NULL;
    long pid_in = 0;
    PyObject* process_name_in = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kw, "lO", kwlist, &pid_in, &process_name_in)) {
        return NULL;
    }
    if (check_stopped(self) < 0) {
        return NULL;
    }

    lst = PyList_New(0);

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    struct EventNode* curr = self->buffer + self->buffer_head_idx;
    PyObject* pid = PyLong_FromLong(pid_in);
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

    // == Load the metadata first ==
    //    Process Name
    {
        PyObject* dict = PyDict_New();
        PyObject* args = PyDict_New();
        PyObject* process_name_string = PyUnicode_FromString("process_name");
        PyObject* process_name = Py_NewRef(process_name_in);
        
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

static void
clear_buffer(TracerObject* self)
{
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
}

static PyObject*
tracer_clear(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (check_stopped(self) < 0) {
        return NULL;
    }
    clear_buffer(self);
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
    // The stack is only reset while stopped, the writers use it
    if (check_stopped(self) < 0) {
        return NULL;
    }

    struct ThreadInfo* info = get_thread_info(self);
    if (!info) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        return NULL;
    }

    info->curr_stack_depth = 0;
    info->ignore_stack_depth = 0;
    info->log_only_depth = 0;

    struct FunctionNode* stack_top = info->stack_top;
    clear_stack(&stack_top);
    info->stack_top = stack_top;

    Py_RETURN_NONE;
}

static PyObject*
add_instant(TracerObject* self, struct ThreadInfo* info, PyObject* args, PyObject* kw)
{
    PyObject* name = NULL;
    PyObject* instant_args = NULL;
    PyObject* scope = NULL;
    struct EventNode* node = NULL;
    static char* kwlist[] = {"name", "args", "scope", NULL};
    const char* allowed_scope[] = {"g", "p", "t"};

    if (!PyArg_ParseTupleAndKeywords(args, kw, "O|OO", kwlist,
                                     &name, &instant_args, &scope)) {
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
            return NULL;
        }
        for (int i = 0; i < 3; i++) {
            if (PyUnicode_CompareWithASCIIString(scope, allowed_scope[i]) == 0) {
                break;
            }
            if (i == 2) {
                PyErr_SetString(PyExc_ValueError, "Scope must be one of 'g', 'p', 't'");
                return NULL;
            }
        }
        Py_INCREF(scope);
    }

    node = get_next_node(self);
    node->ntype = INSTANT_NODE;
    node->tid = info->tid;
    node->ts = get_ts();
    node->data.instant.name = Py_NewRef(name);
    node->data.instant.args = Py_NewRef(instant_args);
    node->data.instant.scope = scope;

    Py_RETURN_NONE;
}

static PyObject*
add_functionarg(TracerObject* self, struct ThreadInfo* info, PyObject* args, PyObject* kw)
{
    PyObject* key = NULL;
    PyObject* value = NULL;
    static char* kwlist[] = {"key", "value", NULL};

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OO", kwlist, &key, &value)) {
        return NULL;
    }

    // A collection in PyDict_New() and the key's __eq__() can run Python
    // code, see writer_enter()
    struct FunctionNode* fnode = info->stack_top;
    if (!fnode->args) {
        fnode->args = PyDict_New();
    }

    PyObject* func_args = Py_NewRef(fnode->args);
    PyDict_SetItem(func_args, key, value);
    Py_DECREF(func_args);

    Py_RETURN_NONE;
}

static PyObject*
add_counter(TracerObject* self, struct ThreadInfo* info, PyObject* args, PyObject* kw)
{
    PyObject* name = NULL;
    PyObject* counter_args = NULL;
    static char* kwlist[] = {"name", "args", NULL};
    struct EventNode* node = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OO", kwlist,
                                     &name, &counter_args)) {
        return NULL;
    }

    node = get_next_node(self);
    node->ntype = COUNTER_NODE;
    node->tid = info->tid;
    node->ts = get_ts();
    node->data.counter.name = Py_NewRef(name);
    node->data.counter.args = Py_NewRef(counter_args);

    Py_RETURN_NONE;
}

static PyObject*
add_object(TracerObject* self, struct ThreadInfo* info, PyObject* args, PyObject* kw)
{
    PyObject* ph = NULL;
    PyObject* id = NULL;
    PyObject* name = NULL;
    PyObject* object_args = NULL;
    static char* kwlist[] = {"ph", "obj_id", "name", "args", NULL};
    struct EventNode* node = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OOO|O", kwlist,
                                     &ph, &id, &name, &object_args)) {
        return NULL;
    }

    if (!object_args) {
        object_args = Py_None;
    }

    node = get_next_node(self);
    node->ntype = OBJECT_NODE;
    node->tid = info->tid;
    node->ts = get_ts();
    node->data.object.ph = Py_NewRef(ph);
    node->data.object.id = Py_NewRef(id);
    node->data.object.name = Py_NewRef(name);
    node->data.object.args = Py_NewRef(object_args);

    Py_RETURN_NONE;
}

static PyObject*
add_raw(TracerObject* self, struct ThreadInfo* info, PyObject* args, PyObject* kw)
{
    PyObject* raw = NULL;
    static char* kwlist[] = {"raw", NULL};
    struct EventNode* node = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kw, "O", kwlist, &raw)) {
        return NULL;
    }

    node = get_next_node(self);
    node->tid = info->tid;
    node->ntype = RAW_NODE;
    node->data.raw = Py_NewRef(raw);

    Py_RETURN_NONE;
}

// The add_*() methods and get_func_args() are writers, see writer_enter()
static PyObject*
add_event(TracerObject* self, PyObject* args, PyObject* kw,
          PyObject* (*add)(TracerObject*, struct ThreadInfo*, PyObject*, PyObject*))
{
    struct ThreadInfo* info = NULL;
    int entered = writer_enter(self, &info, 1);
    if (entered <= 0) {
        if (entered < 0) {
            return NULL;
        }
        Py_RETURN_NONE;
    }
    PyObject* ret = add(self, info, args, kw);
    writer_exit(info);
    return ret;
}

static PyObject*
tracer_addinstant(TracerObject* self, PyObject* args, PyObject* kw)
{
    return add_event(self, args, kw, add_instant);
}

static PyObject*
tracer_addfunctionarg(TracerObject* self, PyObject* args, PyObject* kw)
{
    return add_event(self, args, kw, add_functionarg);
}

static PyObject*
tracer_addcounter(TracerObject* self, PyObject* args, PyObject* kw)
{
    return add_event(self, args, kw, add_counter);
}

static PyObject*
tracer_addobject(TracerObject* self, PyObject* args, PyObject* kw)
{
    return add_event(self, args, kw, add_object);
}

static PyObject*
tracer_addraw(TracerObject* self, PyObject* args, PyObject* kw)
{
    return add_event(self, args, kw, add_raw);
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

    // This call is counted, and uncounted when it returns
    current_value = info->ignore_stack_depth - own_c_call_counted(self);
    info->ignore_stack_depth = PyLong_AsLong(value) + own_c_call_counted(self);

    return Py_BuildValue("i", current_value);
}

// @log_only calls these around the decorated function. In log_only mode, a
// thread only traces the calls below the outermost @log_only call, up to its
// depth, like max_stack_depth does below where the tracing started. Outside
// of it, log_only_depth is 0, so the thread ignores every call, like ones
// beyond max_stack_depth. The wrapper of @log_only is ignored like the rest
// of VizTracer, so enter() also stops ignoring the calls under it, like
// setignorestackcounter(0). It returns the depths for exit() to restore, or
// None if it changed nothing.
static PyObject*
tracer_log_only_enter(TracerObject* self, PyObject* depth_obj)
{
    long depth = PyLong_AsLong(depth_obj);
    if (depth == -1 && PyErr_Occurred()) {
        return NULL;
    }
    if (!CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ONLY) || !is_collecting(self) ||
            in_tracer_code(self)) {
        Py_RETURN_NONE;
    }
    struct ThreadInfo* info = get_thread_info(self);
    if (!info) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to get thread info. This should not happen.");
        return NULL;
    }
    if (info->paused) {
        Py_RETURN_NONE;
    }

    // This call is counted, and uncounted when it returns
    int this_call = own_c_call_counted(self);
    PyObject* saved = Py_BuildValue("ii", info->ignore_stack_depth - this_call, info->log_only_depth);
    if (saved) {
        info->ignore_stack_depth = this_call;
        if (info->log_only_depth) {
            // Nested @log_only calls count from the outermost one, without
            // the frame of this wrapper
            info->log_only_depth += 1;
        } else {
            if (depth <= 0 || depth > INT_MAX / 2) {
                depth = INT_MAX / 2;
            }
            // The decorated function is at the depth of the caller of this call
            info->log_only_depth = info->curr_stack_depth - this_call + (int)depth;
        }
    }
    return saved;
}

static PyObject*
tracer_log_only_exit(TracerObject* self, PyObject* saved)
{
    int ignore_stack_depth = 0;
    int log_only_depth = 0;
    struct ThreadInfo* info = find_thread_info(self);
    // stop() or reset_stack() may have reset the depths already
    if (saved == Py_None || !info || !info->log_only_depth) {
        Py_RETURN_NONE;
    }
    if (!PyArg_ParseTuple(saved, "ii", &ignore_stack_depth, &log_only_depth)) {
        return NULL;
    }
    info->ignore_stack_depth = ignore_stack_depth + own_c_call_counted(self);
    info->log_only_depth = log_only_depth;
    Py_RETURN_NONE;
}

static PyObject*
get_functionarg(TracerObject* self, struct ThreadInfo* info, PyObject* args, PyObject* kw)
{
    struct FunctionNode* fnode = info->stack_top;
    if (!fnode->args) {
        Py_RETURN_NONE;
    }

    return Py_NewRef(fnode->args);
}

static PyObject*
tracer_getfunctionarg(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    return add_event(self, NULL, NULL, get_functionarg);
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
    {"_start_sparse", (PyCFunction)tracer_start_sparse, METH_NOARGS, "start collecting without tracing the calls"},
    {"_claim", (PyCFunction)tracer_claim, METH_NOARGS, "make the tracer the active one"},
    {"stop", (PyCFunction)tracer_stop, METH_O, "stop profiling"},
    {"load", (PyCFunction)tracer_load, METH_VARARGS|METH_KEYWORDS, "load buffer"},
    {"dump", (PyCFunction)tracer_dump, METH_VARARGS|METH_KEYWORDS, "dump buffer to a binary writable object"},
    {"clear", (PyCFunction)tracer_clear, METH_NOARGS, "clear buffer"},
    {"_control_enter", (PyCFunction)tracer_control_enter, METH_NOARGS, "enter a method that controls the tracer"},
    {"_control_exit", (PyCFunction)tracer_control_exit, METH_NOARGS, "exit a method that controls the tracer"},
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
    {"_log_only_enter", (PyCFunction)tracer_log_only_enter, METH_O, "enter a @log_only call"},
    {"_log_only_exit", (PyCFunction)tracer_log_only_exit, METH_O, "exit a @log_only call"},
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
    // Create the key here rather than in __init__, which can run more than
    // once or fail early, so that every Tracer owns exactly one key
#if _WIN32
    DWORD tls_index = TlsAlloc();
    if (tls_index == TLS_OUT_OF_INDEXES) {
#else
    pthread_key_t thread_key;
    if (pthread_key_create(&thread_key, snaptrace_threaddestructor)) {
#endif
        PyErr_SetString(PyExc_RuntimeError, "VizTracer: Failed to create the thread-local storage key");
        return NULL;
    }

    TracerObject* self = (TracerObject*) type->tp_alloc(type, 0);
    if (self) {
#if _WIN32
        self->dwTlsIndex = tls_index;
#else
        self->thread_key = thread_key;
#endif
        set_collecting(self, 0);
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
    } else {
#if _WIN32
        TlsFree(tls_index);
#else
        pthread_key_delete(thread_key);
#endif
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

    return 0;
}

static void
Tracer_dealloc(TracerObject* self)
{
    // A log_sparse tracer can be freed without stopping it
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    if (curr_tracer == self) {
        curr_tracer = NULL;
    }
    SNAPTRACE_THREAD_PROTECT_END();
    clear_buffer(self);
    if (self->lib_file_path) {
        PyMem_FREE(self->lib_file_path);
    }
    Py_XDECREF(self->include_files);
    Py_XDECREF(self->exclude_files);
    PyMem_FREE(self->buffer);

    // A thread that exits later must not reach this tracer through its info,
    // so detach all of them before the MetadataNodes are freed. Only the
    // current thread's info can be freed here: another thread may be exiting
    // and already have handed its info to snaptrace_threaddestructor(), which
    // frees it. The infos of threads that exit after the key is deleted leak,
    // but they no longer own anything.
    struct ThreadInfo* curr_info = find_thread_info(self);
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    for (struct MetadataNode* node = self->metadata_head; node; node = node->next) {
        if (node->thread_info) {
            snaptrace_releasethreadinfo(node->thread_info);
        }
    }
    if (curr_info) {
        snaptrace_releasethreadinfo(curr_info);
        PyMem_FREE(curr_info);
    }
    SNAPTRACE_THREAD_PROTECT_END();
#if _WIN32
    TlsFree(self->dwTlsIndex);
#else
    pthread_key_delete(self->thread_key);
#endif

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
