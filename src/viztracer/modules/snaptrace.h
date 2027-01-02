// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#ifndef __SNAPTRACE_H__
#define __SNAPTRACE_H__

#include <Python.h>
#include <frameobject.h>
#if _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif

#ifdef Py_GIL_DISABLED
// The free threading implementation of SNAPTRACE_THREAD_PROTECT_START/END uses
// a per-tracer mutex. The mutex is acquired in SNAPTRACE_THREAD_PROTECT_START
// and released in SNAPTRACE_THREAD_PROTECT_END.
// NOTE: these macros delimit a C scope so any variables accessed after
// a SNAPTRACE_THREAD_PROTECT_END need to be declared before
// SNAPTRACE_THREAD_PROTECT_START.
extern PyMutex snaptrace_mutex;
#define SNAPTRACE_THREAD_PROTECT_START(m) Py_BEGIN_CRITICAL_SECTION_MUTEX(m)
#define SNAPTRACE_THREAD_PROTECT_END() Py_END_CRITICAL_SECTION()
#else
// The default implementation is a no-op.
#define SNAPTRACE_THREAD_PROTECT_START(m)
#define SNAPTRACE_THREAD_PROTECT_END(m)
#endif

#ifndef Py_MONITORING_H
// monitoring.h is only available after 3.13, this is a fix
// to support the following events on 3.12 
#define PY_MONITORING_EVENT_PY_START 0
#define PY_MONITORING_EVENT_PY_RESUME 1
#define PY_MONITORING_EVENT_PY_RETURN 2
#define PY_MONITORING_EVENT_PY_YIELD 3
#define PY_MONITORING_EVENT_CALL 4
#define PY_MONITORING_EVENT_LINE 5
#define PY_MONITORING_EVENT_INSTRUCTION 6
#define PY_MONITORING_EVENT_JUMP 7
#define PY_MONITORING_EVENT_BRANCH 8
#define PY_MONITORING_EVENT_STOP_ITERATION 9
#define PY_MONITORING_EVENT_RAISE 10
#define PY_MONITORING_EVENT_EXCEPTION_HANDLED 11
#define PY_MONITORING_EVENT_PY_UNWIND 12
#define PY_MONITORING_EVENT_PY_THROW 13
#define PY_MONITORING_EVENT_RERAISE 14
#define PY_MONITORING_EVENT_C_RETURN 15
#define PY_MONITORING_EVENT_C_RAISE 16
#endif


#define SNAPTRACE_MAX_STACK_DEPTH (1 << 0)
#define SNAPTRACE_INCLUDE_FILES (1 << 1)
#define SNAPTRACE_EXCLUDE_FILES (1 << 2)
#define SNAPTRACE_IGNORE_C_FUNCTION (1 << 3)
#define SNAPTRACE_LOG_RETURN_VALUE (1 << 4)
#define SNAPTRACE_LOG_FUNCTION_ARGS (1 << 6)
#define SNAPTRACE_IGNORE_FROZEN (1 << 7)
#define SNAPTRACE_LOG_ASYNC (1 << 8)
#define SNAPTRACE_TRACE_SELF (1 << 9)
#define SNAPTRACE_LOG_ONLY (1 << 10)
#define SNAPTRACE_STREAMING (1 << 11)

#define SET_FLAG(reg, flag) ((reg) |= (flag))
#define UNSET_FLAG(reg, flag) ((reg) &= (~(flag)))

#define CHECK_FLAG(reg, flag) (((reg) & (flag)) != 0) 

#ifndef Py_NO_INLINE
// Py_NO_INLINE is new in Python 3.11
#define Py_NO_INLINE _Py_NO_INLINE
#endif

#define SNAPTRACE_TOOL_ID 2

struct FunctionNode {
    struct FunctionNode* next;
    struct FunctionNode* prev;
    int64_t ts;
    PyObject* args;
    // PyCodeObject* for Python function, PyCFunctionObject* or
    // PyMethodDescrObject* for C function
    PyObject* func;
    // The type of __self__ if func is a method descriptor, otherwise NULL
    PyTypeObject* self_type;
};

struct ThreadInfo {
    int paused;
    int curr_stack_depth;
    int ignore_stack_depth;
    // With log_only, the calls are only traced below this depth, see
    // tracer_log_only_enter(). 0 outside of @log_only
    int log_only_depth;
    unsigned long tid;
    struct FunctionNode* stack_top;
    PyObject* curr_task;
    PyFrameObject* curr_task_frame;
    struct MetadataNode* metadata_node;
    // The number of writers this thread is in, see writer_enter()
    int writer_depth;
#ifdef Py_GIL_DISABLED
    // The node this thread fills, only in streaming mode, see is_filling()
    struct EventNode* filling;
#endif
    // Set when the thread has exited, see snaptrace_threaddestructor()
    int exited;
    // Links the infos being freed, see free_exited_threads()
    struct ThreadInfo* next_exited;
};

struct MetadataNode {
    struct MetadataNode* next;
    unsigned long tid;
    PyObject* name;
    struct ThreadInfo* thread_info;
    // A dump of swap_buffer() has the name
    int name_dumped;
};

typedef struct {
    PyObject_HEAD
#if _WIN32
    DWORD dwTlsIndex;
#else
    pthread_key_t thread_key;
#endif
    int collecting;
    unsigned long total_entries;
    unsigned int check_flags;
    int verbose;
    char* lib_file_path;
    size_t lib_file_path_len;
    int max_stack_depth;
    PyObject* include_files;
    PyObject* exclude_files;
    // The include_files or exclude_files the callbacks use, see tracer_start()
    PyObject* filter_files;
    PyObject* log_func_repr;
    double min_duration;
    struct EventNode* buffer;
    long buffer_size;
    long buffer_head_idx;
    long buffer_tail_idx;
    // In streaming mode, flush() swaps the buffer with this empty one of the
    // same size. NULL before the first flush() and during one
    struct EventNode* standby_buffer;
    double stream_interval;
    int64_t sync_marker;
    struct MetadataNode* metadata_head;
    // start() enabled the tracing callbacks, log_sparse doesn't
    int tracing_calls;
} TracerObject;

static inline int
is_collecting(TracerObject* self)
{
#ifdef Py_GIL_DISABLED
    return _Py_atomic_load_int(&self->collecting);
#else
    return self->collecting;
#endif
}

static inline void
set_collecting(TracerObject* self, int collecting)
{
#ifdef Py_GIL_DISABLED
    _Py_atomic_store_int(&self->collecting, collecting);
#else
    self->collecting = collecting;
#endif
}

// A writer that can only run while the tracer is collecting. Return 1 if it
// can write, 0 if not and -1 on error
int enter_writer(TracerObject* self, struct ThreadInfo** info_out);
void exit_writer(struct ThreadInfo* info);

// The buffer that a flush() took from the writers. It doesn't change anymore
typedef struct {
    struct EventNode* nodes;
    long head_idx;
    long tail_idx;
    // The (tid, name) of the threads
    PyObject* thread_names;
} RetiredBuffer;

int swap_buffer(TracerObject* self, RetiredBuffer* retired, int all_names);
void return_buffer(TracerObject* self, RetiredBuffer* retired);

// Raise RuntimeError unless the buffer can be walked, see snaptrace.c
int check_stopped(TracerObject* self);

// Release objects of the tracer between these, see snaptrace.c
void begin_release(void);
void end_release(void);

extern PyObject* threading_module;
extern PyObject* json_module;
extern PyObject* asyncio_module;
extern PyObject* asyncio_tasks_module;

#endif
