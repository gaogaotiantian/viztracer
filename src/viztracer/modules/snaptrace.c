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
PyObject* sys_monitoring_disable = NULL;
// Whether the callbacks disabled any events since the last restart_events()
static int events_disabled = 0;

PyObject* curr_task_getters[2] = {0};

#ifdef Py_GIL_DISABLED
PyMutex snaptrace_mutex = {0};
#endif

// The thread in a method that controls a tracer, see tracer_control_enter()
static uintptr_t control_owner = 0;
static int control_depth = 0;

// The thread between begin_release() and end_release(), 0 if there is none
static uintptr_t releasing_thread = 0;

static inline uintptr_t
get_releasing_thread(void)
{
#ifdef Py_GIL_DISABLED
    return _Py_atomic_load_uintptr(&releasing_thread);
#else
    return releasing_thread;
#endif
}

static inline void
set_releasing_thread(uintptr_t ident)
{
#ifdef Py_GIL_DISABLED
    _Py_atomic_store_uintptr(&releasing_thread, ident);
#else
    releasing_thread = ident;
#endif
}

// Releasing an object can run any code, like its __del__(). The methods that
// control the tracer release the objects in its buffer and stacks between these
// two calls. Until then nothing can control the tracer, see check_control(), or
// free the info of a thread that exits, so that code can't change what they
// work on. The writers have writer_enter() for the same.
// Only the thread that controls the tracer uses them, and they don't nest, as the
// methods that do call check_control() first.
void
begin_release(void)
{
    set_releasing_thread((uintptr_t)PyThread_get_thread_ident());
}

void
end_release(void)
{
    set_releasing_thread(0);
}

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
#ifdef Py_GIL_DISABLED
// Whether a thread took one of the count nodes from start, but has not filled
// it yet. With the GIL, a thread doesn't release it before the node is filled.
// Call with snaptrace_mutex held
static int
is_filling(TracerObject* self, struct EventNode* start, long count)
{
    for (struct MetadataNode* node = self->metadata_head; node; node = node->next) {
        if (node->thread_info) {
            struct EventNode* filling = _Py_atomic_load_ptr_acquire(&node->thread_info->filling);
            if (filling && filling >= start && filling < start + count) {
                return 1;
            }
        }
    }
    return 0;
}

static void
yield_thread(void)
{
    // Detach, as the other thread may need a stop-the-world
    Py_BEGIN_ALLOW_THREADS
#if _WIN32
    SwitchToThread();
#else
    sched_yield();
#endif
    Py_END_ALLOW_THREADS
}
#endif

static Py_NO_INLINE struct EventNode*
get_next_node_streaming(TracerObject* self, struct ThreadInfo* info)
{
    // Like get_next_node(), but nothing can run Python code or block between
    // taking a node and filling it, as swap_buffer() waits for it. So make
    // room in a full buffer first.
    struct EventNode* node = NULL;

    while (1) {
        struct EventNode dropped;
        int busy = 0;

        SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
        long next_idx = self->buffer_tail_idx + 1;
        if (next_idx >= self->buffer_size) {
            next_idx = 0;
        }
        if (next_idx != self->buffer_head_idx) {
            node = self->buffer + self->buffer_tail_idx;
            self->buffer_tail_idx = next_idx;
            self->total_entries += 1;
#ifdef Py_GIL_DISABLED
            _Py_atomic_store_ptr(&info->filling, node);
#endif
        } else {
            struct EventNode* oldest = self->buffer + self->buffer_head_idx;
#ifdef Py_GIL_DISABLED
            // The whole buffer can wrap while a thread fills a node
            busy = is_filling(self, oldest, 1);
#endif
            if (!busy) {
                dropped = *oldest;
                // The next writer doesn't set every field of the node
                memset(&oldest->data, 0, sizeof(oldest->data));
                self->buffer_head_idx += 1;
                if (self->buffer_head_idx >= self->buffer_size) {
                    self->buffer_head_idx = 0;
                }
            }
        }
        SNAPTRACE_THREAD_PROTECT_END();

        if (node) {
            return node;
        }
#ifdef Py_GIL_DISABLED
        if (busy) {
            yield_thread();
            continue;
        }
#endif
        clear_node(&dropped);
    }
}

// The writer filled the node from get_next_node()
static inline void
node_filled(TracerObject* self, struct ThreadInfo* info)
{
#ifdef Py_GIL_DISABLED
    if (CHECK_FLAG(self->check_flags, SNAPTRACE_STREAMING)) {
        _Py_atomic_store_ptr_release(&info->filling, NULL);
    }
#endif
}

static inline struct EventNode*
get_next_node(TracerObject* self, struct ThreadInfo* info)
{
    if (CHECK_FLAG(self->check_flags, SNAPTRACE_STREAMING)) {
        return get_next_node_streaming(self, info);
    }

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

void
clear_stack(struct FunctionNode** stack_top) {
    Py_CLEAR((*stack_top)->args);
    Py_CLEAR((*stack_top)->func);
    Py_CLEAR((*stack_top)->self_type);
    while ((*stack_top)->prev) {
        (*stack_top) = (*stack_top) -> prev;
        Py_CLEAR((*stack_top)->args);
        Py_CLEAR((*stack_top)->func);
        Py_CLEAR((*stack_top)->self_type);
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

static unsigned long
get_tid(void)
{
#if _WIN32
    return GetCurrentThreadId();
#elif defined(__APPLE__)
    __uint64_t tid = 0;
    if (pthread_threadid_np(NULL, &tid)) {
        return (unsigned long)pthread_self();
    }
    return tid;
#elif defined(__FreeBSD__)
    return pthread_getthreadid_np();
#else
    return syscall(SYS_gettid);
#endif
}

static struct ThreadInfo* take_exited_threads(TracerObject* self);
static void free_taken_threads(struct ThreadInfo* exited);

// Out of line, so get_thread_info() is small enough to inline
static Py_NO_INLINE struct ThreadInfo*
snaptrace_createthreadinfo(TracerObject* self) {
    // Raw memory, as a thread can mark its info after the interpreter is gone
    struct ThreadInfo* info = PyMem_RawCalloc(1, sizeof(struct ThreadInfo));
    info->stack_top = (struct FunctionNode*) PyMem_Calloc(1, sizeof(struct FunctionNode));

    info->tid = get_tid();

#if _WIN32
    TlsSetValue(self->dwTlsIndex, info);
#else
    pthread_setspecific(self->thread_key, info);
#endif

    PyGILState_STATE state = PyGILState_Ensure();
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);

    // Take them before looking for the tid, it can be the one of an exited
    // thread. stop() can be reading their stacks during a release, so they stay
    // then. If this thread reuses the tid of one, that one leaks
    struct ThreadInfo* exited = get_releasing_thread() ? NULL : take_exited_threads(self);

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
            node->name_dumped = 0;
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

    // This can run code that adds events, and stop() only waits for that if
    // this thread's info is registered
    free_taken_threads(exited);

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
        Py_XDECREF(node->self_type);
        PyMem_FREE(node);
        node = next;
    }
    Py_XDECREF(curr_task);
    Py_XDECREF(curr_task_frame);
}

#if !defined(_WIN32)
// Runs on a thread that exits. Another thread can hold the GIL or
// snaptrace_mutex while it joins this one, so waiting for either of them here
// would deadlock. The interpreter can also be gone already. So this only marks
// the info, and free_exited_threads() frees it later. It must not touch the
// info after that.
static void
snaptrace_threaddestructor(void* key) {
    struct ThreadInfo* info = key;
    __atomic_store_n(&info->exited, 1, __ATOMIC_RELEASE);
}
#endif

static inline int
has_exited(struct ThreadInfo* info)
{
#if _WIN32
    // TlsAlloc() has no destructors, so the infos are never marked
    return 0;
#else
    return __atomic_load_n(&info->exited, __ATOMIC_ACQUIRE);
#endif
}

// Detach the infos of the threads that have exited from the tracer, and return
// them as a list for free_taken_threads(). This runs no Python code.
// Call with the GIL and snaptrace_mutex held, like the functions below.
static struct ThreadInfo*
take_exited_threads(TracerObject* self)
{
    struct ThreadInfo* exited = NULL;
    for (struct MetadataNode* node = self->metadata_head; node; node = node->next) {
        struct ThreadInfo* info = node->thread_info;
        if (info && has_exited(info)) {
            node->thread_info = NULL;
            info->metadata_node = NULL;
            info->next_exited = exited;
            exited = info;
        }
    }
    return exited;
}

// This can run arbitrary code
static void
free_taken_threads(struct ThreadInfo* exited)
{
    while (exited) {
        struct ThreadInfo* info = exited;
        exited = info->next_exited;
        snaptrace_releasethreadinfo(info);
        PyMem_RawFree(info);
    }
}

// Free the infos of the threads that have exited. Creating an info also does
// it, so they don't pile up in a program that keeps starting threads.
static void
free_exited_threads(TracerObject* self)
{
    free_taken_threads(take_exited_threads(self));
}

// =============================================================================
// stop() vs. writers
// =============================================================================

// The writers, the tracing callbacks, add_*() and get_func_args(), increment
// their thread's writer_depth for their whole duration, and only touch the
// trace data if collecting is still set after incrementing it. stop() clears
// collecting and waits for the other threads' writer_depth to drop to 0 before
// it flushes the stacks, and dump(), clear(), reset_stack() and the setters
// need collecting == 0, so nothing walks, frees or changes what a writer uses.
//
// The callbacks can run Python code, like the repr of an argument, which can
// release the GIL. That code runs with its thread's writer_depth above 0, so it
// can't control the tracer, as stop() would wait for itself. Its add_*() calls
// are ignored, and pause() and resume() do nothing, as CPython doesn't call the
// callbacks there anyway.
//
// The checks of collecting before and after incrementing writer_depth both
// matter. The first one keeps writers arriving during stop() from making it
// wait. The second one catches a stop() that cleared collecting after the first
// check, but read this writer_depth before it was incremented. Without the GIL,
// both sides use seq_cst atomics, so either the second check sees
// collecting == 0, or stop() sees the incremented writer_depth.

// Only its own thread changes writer_depth, so it doesn't need an atomic add.
// A fork can reset it in a writer, see snaptrace_atfork_child(), so
// decrementing it stops at 0.
#ifdef Py_GIL_DISABLED
#define LOAD_FLAG(flag) _Py_atomic_load_int(&(flag))
#define STORE_FLAG(flag, value) _Py_atomic_store_int(&(flag), (value))
#define LOAD_COUNTER(counter) _Py_atomic_load_int(&(counter))
#define INCREMENT_COUNTER(counter) _Py_atomic_store_int(&(counter), (counter) + 1)
#define DECREMENT_COUNTER(counter) \
    _Py_atomic_store_int_release(&(counter), (counter) > 0 ? (counter) - 1 : 0)
#else
#define LOAD_FLAG(flag) (flag)
#define STORE_FLAG(flag, value) ((flag) = (value))
#define LOAD_COUNTER(counter) (counter)
#define INCREMENT_COUNTER(counter) ((counter) += 1)
#define DECREMENT_COUNTER(counter) ((counter) = (counter) > 0 ? (counter) - 1 : 0)
#endif

// Return 1 and the thread info if the writer can write, 0 if it should skip
// the event, and -1 on error. A writer skips what runs in another writer of
// the thread: CPython doesn't call the callbacks while one runs, but they can
// run in an add_*() call, from a finalizer or __eq__(). The code the tracer
// runs isn't traced, like its own methods, see is_traced_cfunc_call().
static inline int
writer_enter(TracerObject* self, struct ThreadInfo** info_out)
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
    if (info->writer_depth > 0) {
        // Code run by the tracer
        return 0;
    }
    INCREMENT_COUNTER(info->writer_depth);
    if (!is_collecting(self)) {
        DECREMENT_COUNTER(info->writer_depth);
        return 0;
    }
    *info_out = info;
    return 1;
}

static inline void
writer_exit(struct ThreadInfo* info)
{
    DECREMENT_COUNTER(info->writer_depth);
}

// Whether the current thread runs code for the tracer, like a __repr__
static inline int
in_tracer_code(TracerObject* self)
{
    struct ThreadInfo* info = find_thread_info(self);
    return info && info->writer_depth > 0;
}

int
enter_writer(TracerObject* self, struct ThreadInfo** info_out)
{
    return writer_enter(self, info_out);
}

void
exit_writer(struct ThreadInfo* info)
{
    writer_exit(info);
}

// Methods that control the tracer call this first
static int
check_control(TracerObject* self)
{
    uintptr_t releasing = get_releasing_thread();
    if (in_tracer_code(self) || releasing == (uintptr_t)PyThread_get_thread_ident()) {
        PyErr_SetString(PyExc_RuntimeError,
            "VizTracer can't be controlled from code run by the tracer, like a __repr__ or a __del__");
        return -1;
    }
    if (releasing) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer is being controlled by another thread");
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
            // A thread killed in a writer never leaves it
            if (info && !has_exited(info) && LOAD_COUNTER(info->writer_depth) > 0) {
                busy = 1;
                break;
            }
            node = node->next;
        }
        SNAPTRACE_THREAD_PROTECT_END();
        if (busy) {
            // Detach, as the writer may need the GIL or a stop-the-world
            Py_BEGIN_ALLOW_THREADS
            // Let a thread preempted in a writer run and leave it.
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
    // writer at fork time, and they would never leave it in the child. The
    // forking thread can be in one too, and a multiprocessing child never
    // returns to it. Without the GIL, another thread may also hold
    // snaptrace_mutex at fork time, and the child would wait on it forever.
#ifdef Py_GIL_DISABLED
    snaptrace_mutex = (PyMutex){0};
#endif
    // The releasing thread is gone, or a multiprocessing child forked in a
    // __del__() and never returns to it
    set_releasing_thread(0);
    // The forking thread keeps controlling the tracer, like in fork_save()
    if (control_owner != (uintptr_t)PyThread_get_thread_ident()) {
        control_owner = 0;
        control_depth = 0;
    }
    if (curr_tracer) {
        // The other threads don't exist in the child, so detach their infos
        // like when a thread exits. Their stacks hold Python objects, which
        // can't be freed before Python is reinitialized, so they leak. Their
        // names stay for the events they wrote before the fork, clear()
        // drops both
        struct ThreadInfo* info = find_thread_info(curr_tracer);
        for (struct MetadataNode* node = curr_tracer->metadata_head; node; node = node->next) {
            // clear() frees the infos of the threads that exited before
            if (node->thread_info && node->thread_info != info && !has_exited(node->thread_info)) {
                node->thread_info->metadata_node = NULL;
                node->thread_info = NULL;
            }
        }
        // The forking thread has a new tid in the child
        if (info) {
            info->writer_depth = 0;
#ifdef Py_GIL_DISABLED
            info->filling = NULL;
#endif
            info->tid = get_tid();
            if (info->metadata_node) {
                info->metadata_node->tid = info->tid;
            }
        }
    }
}
#endif

// =============================================================================
// Tracing function, triggered when FEE
// =============================================================================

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

// VizTracer's own code is ignored with everything it calls
static inline int
is_tracer_file(TracerObject* self, PyObject* co_filename)
{
    return !CHECK_FLAG(self->check_flags, SNAPTRACE_TRACE_SELF) &&
           self->lib_file_path && co_filename && PyUnicode_Check(co_filename) &&
           unicode_startswith(co_filename, self->lib_file_path, self->lib_file_path_len);
}

// Whether include_files/exclude_files filter out the code, see skip_code().
// Out of line, so skip_code() is small enough to inline
static Py_NO_INLINE int
filter_skips_code(TracerObject* self, PyCodeObject* code)
{
    PyObject* co_filename = code->co_filename;
    if (is_tracer_file(self, co_filename)) {
        return 0;
    }
    int is_include = CHECK_FLAG(self->check_flags, SNAPTRACE_INCLUDE_FILES);
    Py_ssize_t length = PyTuple_GET_SIZE(self->filter_files);
    for (Py_ssize_t i = 0; i < length; i++) {
        PyObject* f = PyTuple_GET_ITEM(self->filter_files, i);
        if (PyUnicode_Tailmatch(co_filename, f, 0, PyUnicode_GET_LENGTH(co_filename), -1) > 0) {
            return !is_include;
        }
    }
    return is_include;
}

// Whether include_files/exclude_files skip the code. Unlike the other
// filters, this skips only the code itself, not what it calls, so the
// callbacks skip all the events of the code, its C calls included, and stop
// the ones they can with sys.monitoring.DISABLE. A skipped code is never on
// the stack, so the code on top of it, or below the C function on top,
// passes. That saves the check for most events of traced code. The settings
// can't change while tracing, so a code is either always skipped or never in
// a session
static inline int
skip_code(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code)
{
    if (!CHECK_FLAG(self->check_flags, SNAPTRACE_INCLUDE_FILES | SNAPTRACE_EXCLUDE_FILES)) {
        return 0;
    }
    struct FunctionNode* top = info->stack_top;
    if (top->func == (PyObject*)code || (top->prev && top->prev->func == (PyObject*)code)) {
        return 0;
    }
    return filter_skips_code(self, code);
}

static int
tracer_pycall_callback(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code)
{
    if (!prepare_before_trace(self, 1, info)) {
        goto cleanup_ignore;
    }

    PyObject* co_filename = code->co_filename;

    if (is_tracer_file(self, co_filename)) {
        goto cleanup_ignore;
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

// self_type is the type of __self__ if func is a method descriptor, otherwise NULL
static int
tracer_ccall_callback(TracerObject* self, struct ThreadInfo* info, PyCodeObject* code, PyObject* func,
                      PyTypeObject* self_type)
{
    if (!prepare_before_trace(self, 1, info)) {
        goto cleanup_ignore;
    }

    // If it's a call, we need a new node, and we need to update the stack
    if (!info->stack_top->next) {
        info->stack_top->next = (struct FunctionNode*) PyMem_Calloc(1, sizeof(struct FunctionNode));
        info->stack_top->next->prev = info->stack_top;
    }
    info->stack_top = info->stack_top->next;
    info->stack_top->ts = get_ts();
    info->stack_top->func = Py_NewRef(func);
    info->stack_top->self_type = (PyTypeObject*)Py_XNewRef(self_type);

    info->curr_stack_depth += 1;

    return 0;

cleanup_ignore:

    info->ignore_stack_depth += 1;
    info->curr_stack_depth += 1;

    return 0;
}

// The return value shares a field of the event with the args, see FEEData.
// Return what to store there, and steal both references. args can be NULL
static PyObject*
pack_return_value(PyObject* args, PyObject* retval)
{
    if (!args && !PyDict_Check(retval) && !PyTuple_Check(retval)) {
        return retval;
    }
    // The return value is added to the args by dump(), because changing a
    // dict can run arbitrary code, and the user may have it
    PyObject* packed = PyTuple_Pack(2, args ? args : Py_None, retval);
    if (!packed) {
        PyErr_Clear();
    }
    Py_XDECREF(args);
    Py_DECREF(retval);
    return packed;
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
            PyObject* func_args = stack_top->args;
            stack_top->args = NULL;
            if (retval) {
                func_args = pack_return_value(func_args, retval);
            }

            struct EventNode* node = get_next_node(self, info);

            set_node_ts_type(node, info->stack_top->ts, PY_RETURN_NODE);
            node->data.fee.dur = dur;
            node->tid = info->tid;
            // steal the reference when return
            node->data.fee.code = call_code;
            stack_top->func = NULL;
            node->data.fee.args = func_args;

            if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
                node->data.fee.asyncio_task = Py_XNewRef(info->curr_task);
            }
            node_filled(self, info);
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

static inline int
is_cfunc(PyObject* func)
{
    return PyCFunction_Check(func) || Py_IS_TYPE(func, &PyMethodDescr_Type);
}

// Move what the event needs to name the C function on the stack into the event
static inline void
set_fee_cfunc(struct EventNode* node, struct FunctionNode* stack_node)
{
    if (Py_IS_TYPE(stack_node->func, &PyMethodDescr_Type)) {
        node->data.fee.ml_name = ((PyMethodDescrObject*)stack_node->func)->d_method->ml_name;
        node->data.fee.owner = (PyObject*)stack_node->self_type;
        stack_node->self_type = NULL;
        return;
    }

    PyCFunctionObject* cfunc = (PyCFunctionObject*)stack_node->func;
    node->data.fee.ml_name = cfunc->m_ml->ml_name;
    // The functions of a module have it as __self__, static methods have none
    if (cfunc->m_module) {
        node->data.fee.owner = Py_NewRef(cfunc->m_module);
    } else if (cfunc->m_self) {
        node->data.fee.owner = Py_NewRef((PyObject*)Py_TYPE(cfunc->m_self));
    } else {
        node->data.fee.owner = NULL;
    }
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
            if (!is_cfunc(stack_top->func)) {
                set_collecting(self, 0);
                PyErr_WarnEx(PyExc_RuntimeWarning,
                    "VizTracer: Unexpected function return, tracing is stopped", 1);
                return 0;
            }

            struct EventNode* node = get_next_node(self, info);

            set_node_ts_type(node, info->stack_top->ts, C_RETURN_NODE);
            node->data.fee.dur = dur;
            node->tid = info->tid;
            set_fee_cfunc(node, stack_top);

            if (CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC)) {
                node->data.fee.asyncio_task = Py_XNewRef(info->curr_task);
            }
            node_filled(self, info);
        }
        // Finish return whether to log the data
        info->stack_top = info->stack_top->prev;

        Py_CLEAR(stack_top->args);
        Py_CLEAR(stack_top->func);
        Py_CLEAR(stack_top->self_type);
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
    
    // arg is the C function, its __self__ is the tracer for its own methods,
    // see is_traced_cfunc_call()
    if ((what == PyTrace_C_CALL || what == PyTrace_C_RETURN || what == PyTrace_C_EXCEPTION) &&
            (CHECK_FLAG(self->check_flags, SNAPTRACE_IGNORE_C_FUNCTION) ||
             ((PyCFunctionObject*)arg)->m_self == (PyObject*)self)) {
        return 0;
    }

    int entered = writer_enter(self, &info);
    if (entered <= 0) {
        return entered;
    }

    PyCodeObject* code = PyFrame_GetCode(frame);

    // The C calls of the code are skipped with it
    if (!skip_code(self, info, code)) {
        switch (what) {
        case PyTrace_CALL:
            ret = tracer_pycall_callback(self, info, code);
            break;
        case PyTrace_C_CALL:
            ret = tracer_ccall_callback(self, info, code, arg, NULL);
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
// they must agree on which calls to trace. The calls of the tracer's own
// methods are neither traced nor counted in the stack depths, so the methods
// don't depend on whether the callbacks see them, which a skipped code or a
// disabled call site hides. The Python code they run is in a writer, see
// writer_enter()
static inline int
is_traced_cfunc_call(TracerObject* self, PyObject* callable, PyObject* self_arg)
{
    if (Py_IS_TYPE(callable, &PyFunction_Type)) {
        // The most common case, skip the subtype check in PyCFunction_Check
        return 0;
    }
    if (PyCFunction_Check(callable)) {
        return PyCFunction_GET_SELF(callable) != (PyObject*)self;
    }
    if (Py_IS_TYPE(callable, &PyMethodDescr_Type)) {
        // Binding raises TypeError if self_arg is not an instance of the
        // descriptor's type, and the call raises it without our callback
        return self_arg != sys_monitoring_missing && self_arg != (PyObject*)self &&
               PyObject_TypeCheck(self_arg, PyDescr_TYPE(callable));
    }
    if (Py_IS_TYPE(callable, &PyMethod_Type)) {
        PyObject* func = PyMethod_GET_FUNCTION(callable);
        return func && PyCFunction_Check(func) && PyCFunction_GET_SELF(func) != (PyObject*)self;
    }
    return 0;
}

// sys.monitoring calls the callbacks with vectorcall. A PyCFunction would add
// cfunction_vectorcall_FASTCALL to every event, so the callbacks are the
// vectorcall slot of this minimal callable instead.
typedef struct {
    PyObject_HEAD
    vectorcallfunc vectorcall;
    TracerObject* tracer;
} MonitoringCallbackObject;

// What a callback returns for a skipped event. PY_THROW, PY_UNWIND, C_RETURN
// and C_RAISE can't be disabled, the last two stop with the CALL at the same
// place. The disabled events stay disabled for the tool until
// sys.monitoring.restart_events(), see restart_disabled_events(). Call it
// before writer_exit(), so stop() sees events_disabled after waiting for the
// writers
static PyObject*
skip_event(int can_disable)
{
    if (!can_disable) {
        Py_RETURN_NONE;
    }
    STORE_FLAG(events_disabled, 1);
    return Py_NewRef(sys_monitoring_disable);
}

static PyObject*
pystart_callback(PyObject* callback, PyCodeObject* code, int can_disable)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    struct ThreadInfo* info = NULL;
    int entered = writer_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    if (skip_code(self, info, code)) {
        PyObject* ret = skip_event(can_disable);
        writer_exit(info);
        return ret;
    }
    int ret = tracer_pycall_callback(self, info, code);
    writer_exit(info);
    if (ret != 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject*
_pystart_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    return pystart_callback(callback, (PyCodeObject*)args[0], 1);
}

static PyObject*
_pythrow_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    return pystart_callback(callback, (PyCodeObject*)args[0], 0);
}

static PyObject*
pyreturn_callback(PyObject* callback, PyCodeObject* code, PyObject* arg, int can_disable)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    struct ThreadInfo* info = NULL;
    int entered = writer_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    if (skip_code(self, info, code)) {
        PyObject* ret = skip_event(can_disable);
        writer_exit(info);
        return ret;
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
    return pyreturn_callback(callback, (PyCodeObject*)args[0], args[2], 1);
}

static PyObject*
_pyunwind_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    // args[2] is the exception, not a return value. Match PyTrace_RETURN,
    // which passes NULL when the function exits with an exception.
    return pyreturn_callback(callback, (PyCodeObject*)args[0], NULL, 0);
}

static PyObject*
_ccall_callback(PyObject* callback, PyObject *const *args, size_t nargsf, PyObject* kwnames)
{
    TracerObject* self = ((MonitoringCallbackObject*)callback)->tracer;
    PyCodeObject* code = (PyCodeObject*)args[0];
    if (!is_traced_cfunc_call(self, args[2], args[3])) {
        Py_RETURN_NONE;
    }
    struct ThreadInfo* info = NULL;
    int entered = writer_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    if (skip_code(self, info, code)) {
        PyObject* ret = skip_event(1);
        writer_exit(info);
        return ret;
    }
    PyObject* func = args[2];
    PyTypeObject* self_type = NULL;
    if (Py_IS_TYPE(func, &PyMethodDescr_Type)) {
        // The event only needs the names of the method and the type. Binding
        // the descriptor to args[3] would create an object for every call
        self_type = Py_TYPE(args[3]);
    } else if (Py_IS_TYPE(func, &PyMethod_Type)) {
        func = PyMethod_GET_FUNCTION(func);
    }
    int ret = tracer_ccall_callback(self, info, code, func, self_type);
    writer_exit(info);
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
    // The function is taken from the stack
    if (!is_traced_cfunc_call(self, args[2], args[3])) {
        Py_RETURN_NONE;
    }
    struct ThreadInfo* info = NULL;
    int entered = writer_enter(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    // The call that disabled its CALL event can still return here
    if (skip_code(self, info, code)) {
        writer_exit(info);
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
    {PY_MONITORING_EVENT_PY_THROW, _pythrow_callback},
    {PY_MONITORING_EVENT_PY_RETURN, _pyreturn_callback},
    {PY_MONITORING_EVENT_PY_YIELD, _pyreturn_callback},
    {PY_MONITORING_EVENT_PY_UNWIND, _pyunwind_callback},
    {PY_MONITORING_EVENT_CALL, _ccall_callback},
    {PY_MONITORING_EVENT_C_RETURN, _creturn_callback},
    {PY_MONITORING_EVENT_C_RAISE, _creturn_callback},
    {0, NULL}
};

// The events disabled by skip_event() would stay disabled for whoever uses
// the tool id next, like the next session or cProfile, so a stopping session
// restarts them. A callback of another thread can still return DISABLE
// after that, so the next session restarts them again.
static int
restart_disabled_events(PyObject* monitoring)
{
    if (!LOAD_FLAG(events_disabled)) {
        return 0;
    }
    PyObject* ret = PyObject_CallMethod(monitoring, "restart_events", NULL);
    if (!ret) {
        return -1;
    }
    Py_DECREF(ret);
    return 0;
}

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

    if (restart_disabled_events(monitoring) < 0) {
        goto cleanup;
    }
    STORE_FLAG(events_disabled, 0);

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

    if (restart_disabled_events(monitoring) < 0) {
        goto cleanup;
    }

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

// stop_collecting() has stopped the writers, and the release keeps the infos of
// the threads that exit during the flush.
static void
tracer__flush_unfinished(TracerObject* self, int flush_as_finish)
{
    begin_release();
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);

    // The calls an exited thread never finished are dropped
    struct ThreadInfo* exited = take_exited_threads(self);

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
            struct EventNode* fee_node = get_next_node(self, info);

            fee_node->tid = meta_node->tid;

            if (flush_as_finish) {
                fee_node->data.fee.dur = get_ts() - func_node->ts;
            } else {
                fee_node->data.fee.dur = 0;
            }

            if (PyCode_Check(func_node->func)) {
                set_node_ts_type(fee_node, func_node->ts, flush_as_finish ? PY_RETURN_NODE : PY_CALL_NODE);
                fee_node->data.fee.code = (PyCodeObject*)Py_NewRef(func_node->func);
                fee_node->data.fee.args = NULL;
            } else {
                set_node_ts_type(fee_node, func_node->ts, flush_as_finish ? C_RETURN_NODE : C_CALL_NODE);
                set_fee_cfunc(fee_node, func_node);
            }

            node_filled(self, info);

            // Clean up the node
            Py_CLEAR(func_node->args);
            Py_CLEAR(func_node->func);
            Py_CLEAR(func_node->self_type);

            func_node = func_node->prev;
            info->curr_stack_depth -= 1;
        }
        info->stack_top = func_node;
        // Returns and resume() don't change these while stopped
        info->curr_stack_depth = 0;
        info->ignore_stack_depth = 0;
        info->log_only_depth = 0;
        info->paused = 0;
        meta_node = meta_node->next;
        Py_XDECREF(curr_task);
        Py_XDECREF(curr_task_frame);
    }

    free_taken_threads(exited);

    SNAPTRACE_THREAD_PROTECT_END();
    end_release();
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
    if (check_control(self) < 0) {
        return NULL;
    }
    // The lists of include_files and exclude_files can change in place, so
    // the callbacks use a copy that can't change while collecting
    if (!is_collecting(self) &&
            CHECK_FLAG(self->check_flags, SNAPTRACE_INCLUDE_FILES | SNAPTRACE_EXCLUDE_FILES)) {
        PyObject* files = CHECK_FLAG(self->check_flags, SNAPTRACE_INCLUDE_FILES) ?
                          self->include_files : self->exclude_files;
        PyObject* filter_files = PySequence_Tuple(files);
        if (!filter_files) {
            return NULL;
        }
        begin_release();
        Py_XSETREF(self->filter_files, filter_files);
        end_release();
    }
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
            // Only this thread pauses. Its events take the ignored path in
            // the callbacks.
            info->paused = 1;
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
        }
    }

    Py_RETURN_NONE;
}

// dump() and clear() walk the buffer, which the writers fill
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
tracer_has_events(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (check_stopped(self) < 0) {
        return NULL;
    }
    return PyBool_FromLong(self->buffer_tail_idx != self->buffer_head_idx);
}

static PyObject*
tracer_clear(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    if (check_stopped(self) < 0) {
        return NULL;
    }
    begin_release();
    clear_buffer(self);

    // The threads without an info have exited, so their names are not
    // needed anymore
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    free_exited_threads(self);
    struct MetadataNode** link = &self->metadata_head;
    while (*link) {
        struct MetadataNode* node = *link;
        if (node->thread_info) {
            link = &node->next;
        } else {
            *link = node->next;
            Py_DECREF(node->name);
            PyMem_FREE(node);
        }
    }
    SNAPTRACE_THREAD_PROTECT_END();
    end_release();
    Py_RETURN_NONE;
}

static void
add_thread_name(PyObject* thread_names, struct MetadataNode* node)
{
    PyObject* item = Py_BuildValue("kO", node->tid, node->name);
    if (!item || PyList_Append(thread_names, item) < 0) {
        // The thread has no name in the trace then
        PyErr_Clear();
    }
    Py_XDECREF(item);
}

// Take the buffer from the writers and give them the empty standby buffer, for
// a flush(). The other threads keep writing, so only one thread can flush at a
// time, which VizTracer.flush() ensures. The caller is a writer, so stop()
// waits for it. A process forked during a flush() doesn't get the retired
// buffer back and allocates another one.
// retired gets the thread names that no previous call had, or all of them.
// Return -1 on error, then nothing changed
int
swap_buffer(TracerObject* self, RetiredBuffer* retired, int all_names)
{
    struct EventNode* standby = self->standby_buffer;

    if (!standby) {
        standby = (struct EventNode*) PyMem_Calloc(self->buffer_size, sizeof(struct EventNode));
        if (!standby) {
            PyErr_NoMemory();
            return -1;
        }
    }
    self->standby_buffer = NULL;

    retired->thread_names = PyList_New(0);
    if (!retired->thread_names) {
        self->standby_buffer = standby;
        return -1;
    }

    // Nothing here runs Python code, so the buffer has all the events of the
    // threads that exited. Their names are not needed after this dump
    struct MetadataNode* exited = NULL;
    struct ThreadInfo* exited_infos = NULL;
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    exited_infos = take_exited_threads(self);
    retired->nodes = self->buffer;
    retired->head_idx = self->buffer_head_idx;
    retired->tail_idx = self->buffer_tail_idx;
    self->buffer = standby;
    self->buffer_head_idx = 0;
    self->buffer_tail_idx = 0;
    struct MetadataNode** link = &self->metadata_head;
    while (*link) {
        struct MetadataNode* node = *link;
        if (node->thread_info) {
            link = &node->next;
        } else {
            *link = node->next;
            node->next = exited;
            exited = node;
        }
    }
    SNAPTRACE_THREAD_PROTECT_END();

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    for (struct MetadataNode* node = self->metadata_head; node; node = node->next) {
        // Without events, there is no dump
        if (retired->head_idx != retired->tail_idx && (all_names || !node->name_dumped)) {
            node->name_dumped = 1;
            add_thread_name(retired->thread_names, node);
        }
    }
    SNAPTRACE_THREAD_PROTECT_END();
    while (exited) {
        struct MetadataNode* next = exited->next;
        if (all_names || !exited->name_dumped) {
            add_thread_name(retired->thread_names, exited);
        }
        Py_DECREF(exited->name);
        PyMem_FREE(exited);
        exited = next;
    }

#ifdef Py_GIL_DISABLED
    // Wait for the writers that took a node of the retired buffer to fill it
    int busy = 1;
    while (busy) {
        SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
        busy = is_filling(self, retired->nodes, self->buffer_size);
        SNAPTRACE_THREAD_PROTECT_END();
        if (busy) {
            yield_thread();
        }
    }
#endif

    // This can run Python code
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    free_taken_threads(exited_infos);
    SNAPTRACE_THREAD_PROTECT_END();
    return 0;
}

// The caller cleared the nodes of the retired buffer
void
return_buffer(TracerObject* self, RetiredBuffer* retired)
{
    if (self->standby_buffer) {
        // The flush() forked, and the child already flushed
        PyMem_FREE(retired->nodes);
    } else {
        self->standby_buffer = retired->nodes;
    }
    retired->nodes = NULL;
    Py_CLEAR(retired->thread_names);
}

// Only the forking thread is in the child, so this doesn't need stop(), which
// would reset the stack of the calls it's still in
static PyObject*
tracer_clear_after_fork(TracerObject* self, PyObject* Py_UNUSED(unused))
{
    int collecting = is_collecting(self);
    set_collecting(self, 0);
    PyObject* result = tracer_clear(self, NULL);
    set_collecting(self, collecting);
    return result;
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
    begin_release();
    clear_stack(&stack_top);
    info->stack_top = stack_top;
    end_release();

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

    node = get_next_node(self, info);
    set_node_ts_type(node, get_ts(), INSTANT_NODE);
    node->tid = info->tid;
    node->data.instant.name = Py_NewRef(name);
    node->data.instant.args = Py_NewRef(instant_args);
    node->data.instant.scope = scope;
    node_filled(self, info);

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

    // A collection in PyDict_New() and the key's __hash__() and __eq__() can
    // run Python code. If that code forks, the child can stop the tracer,
    // which frees the dict, see snaptrace_atfork_child()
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

    node = get_next_node(self, info);
    set_node_ts_type(node, get_ts(), COUNTER_NODE);
    node->tid = info->tid;
    node->data.counter.name = Py_NewRef(name);
    node->data.counter.args = Py_NewRef(counter_args);
    node_filled(self, info);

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

    node = get_next_node(self, info);
    set_node_ts_type(node, get_ts(), OBJECT_NODE);
    node->tid = info->tid;
    node->data.object.ph = Py_NewRef(ph);
    node->data.object.id = Py_NewRef(id);
    node->data.object.name = Py_NewRef(name);
    node->data.object.args = Py_NewRef(object_args);
    node_filled(self, info);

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

    node = get_next_node(self, info);
    node->tid = info->tid;
    // The raw dict has its own timestamp
    set_node_ts_type(node, 0, RAW_NODE);
    node->data.raw = Py_NewRef(raw);
    node_filled(self, info);

    Py_RETURN_NONE;
}

// The add_*() methods and get_func_args() are writers, see writer_enter()
static PyObject*
add_event(TracerObject* self, PyObject* args, PyObject* kw,
          PyObject* (*add)(TracerObject*, struct ThreadInfo*, PyObject*, PyObject*))
{
    struct ThreadInfo* info = NULL;
    int entered = writer_enter(self, &info);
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

    current_value = info->ignore_stack_depth;
    info->ignore_stack_depth = PyLong_AsLong(value);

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

    PyObject* saved = Py_BuildValue("ii", info->ignore_stack_depth, info->log_only_depth);
    if (saved) {
        info->ignore_stack_depth = 0;
        if (info->log_only_depth) {
            // Nested @log_only calls count from the outermost one, without
            // the frame of this wrapper, which counts unless the filters
            // skip it with trace_self
            PyCodeObject* wrapper = PyFrame_GetCode(PyEval_GetFrame());
            info->log_only_depth += !skip_code(self, info, wrapper);
            Py_DECREF(wrapper);
        } else {
            if (depth <= 0 || depth > INT_MAX / 2) {
                depth = INT_MAX / 2;
            }
            // The decorated function is at the depth of the caller of this call
            info->log_only_depth = info->curr_stack_depth + (int)depth;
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
    info->ignore_stack_depth = ignore_stack_depth;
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
    {"dump", (PyCFunction)tracer_dump, METH_VARARGS|METH_KEYWORDS, "dump buffer to a binary writable object"},
    {"_has_events", (PyCFunction)tracer_has_events, METH_NOARGS, "whether the buffer has events"},
    {"_dump_and_swap", (PyCFunction)tracer_dump_and_swap, METH_VARARGS, "dump buffer while tracing, in streaming mode"},
    {"clear", (PyCFunction)tracer_clear, METH_NOARGS, "clear buffer"},
    {"_clear_after_fork", (PyCFunction)tracer_clear_after_fork, METH_NOARGS, "clear the buffer inherited from the parent process"},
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
        self->filter_files = NULL;
        self->min_duration = 0;
        self->buffer = NULL;
        self->buffer_head_idx = 0;
        self->buffer_tail_idx = 0;
        self->standby_buffer = NULL;
        self->stream_interval = 0;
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
    Py_XDECREF(self->filter_files);
    PyMem_FREE(self->buffer);
    PyMem_FREE(self->standby_buffer);

    // Free what the infos own, before the MetadataNodes are freed. The infos
    // of the threads that are still running leak, but they no longer own
    // anything: such a thread can be exiting and about to mark its info.
    struct ThreadInfo* curr_info = find_thread_info(self);
    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    free_exited_threads(self);
    for (struct MetadataNode* node = self->metadata_head; node; node = node->next) {
        if (node->thread_info) {
            snaptrace_releasethreadinfo(node->thread_info);
        }
    }
    if (curr_info) {
        snaptrace_releasethreadinfo(curr_info);
        PyMem_RawFree(curr_info);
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
    sys_monitoring_disable = PyObject_GetAttrString(monitoring, "DISABLE");
    Py_DECREF(monitoring);
#endif

    quicktime_init();

    return m;
}
