// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#include <Python.h>
#include <string.h>

#include "pythoncapi_compat.h"
#include "eventnode.h"
#include "quicktime.h"
#include "snaptrace.h"
#include "dump.h"


// Buffered output to a Python object's write(bytes) method. The error flag is
// sticky: after any failure the pending exception stays set, every later
// helper is a no-op, and dump() returns NULL.
typedef struct Writer {
    PyObject* write;
    int failed;
    size_t len;
    char buf[1 << 16];
} Writer;

static void
w_send(Writer* w, const char* s, size_t n)
{
    PyObject* bytes = PyBytes_FromStringAndSize(s, (Py_ssize_t)n);
    if (bytes == NULL) {
        w->failed = 1;
        return;
    }
    PyObject* ret = PyObject_CallOneArg(w->write, bytes);
    Py_DECREF(bytes);
    if (ret == NULL) {
        w->failed = 1;
        return;
    }
    Py_DECREF(ret);
}

static void
w_flush(Writer* w)
{
    if (w->failed || w->len == 0) {
        return;
    }
    size_t len = w->len;
    w->len = 0;
    w_send(w, w->buf, len);
}

static void
w_bytes(Writer* w, const char* s, size_t n)
{
    if (w->failed) {
        return;
    }
    // Chunks that can't fit in the buffer, even after a flush, go straight
    // to the file object
    if (n > sizeof(w->buf) || w->len + n > sizeof(w->buf)) {
        w_flush(w);
        if (w->failed) {
            return;
        }
        if (n > sizeof(w->buf)) {
            w_send(w, s, n);
            return;
        }
    }
    memcpy(w->buf + w->len, s, n);
    w->len += n;
}

#define W_LIT(w, lit) w_bytes(w, lit, sizeof(lit) - 1)

// Hand-rolled so the dump hot path never calls into printf
static void
w_int(Writer* w, long long v)
{
    char b[24];
    char* p = b + sizeof(b);
    unsigned long long u;

    if (v < 0) {
        u = -(unsigned long long)v;
    } else {
        u = v;
    }
    do {
        *--p = (char)('0' + u % 10);
        u /= 10;
    } while (u);
    if (v < 0) {
        *--p = '-';
    }
    w_bytes(w, p, b + sizeof(b) - p);
}

// Microseconds in the fixed %lld.%03lld format dump always used: the sign,
// the integer part, '.', then three zero-padded digits
static void
w_us(Writer* w, long long ns)
{
    unsigned long long u;

    if (ns < 0) {
        W_LIT(w, "-");
        u = -(unsigned long long)ns;
    } else {
        u = ns;
    }
    w_int(w, (long long)(u / 1000));
    W_LIT(w, ".");
    unsigned long long r = u % 1000;
    char digits[3];
    digits[0] = (char)('0' + r / 100);
    digits[1] = (char)('0' + r / 10 % 10);
    digits[2] = (char)('0' + r % 10);
    w_bytes(w, digits, 3);
}

static void
w_escaped_byte(Writer* w, unsigned char c)
{
    switch (c) {
        case '"': W_LIT(w, "\\\""); return;
        case '\\': W_LIT(w, "\\\\"); return;
        case '\b': W_LIT(w, "\\b"); return;
        case '\f': W_LIT(w, "\\f"); return;
        case '\n': W_LIT(w, "\\n"); return;
        case '\r': W_LIT(w, "\\r"); return;
        case '\t': W_LIT(w, "\\t"); return;
        default:
            W_LIT(w, "\\u00");
            char hex[2];
            hex[0] = (char)(c < 0xa0 ? '0' + (c >> 4) : 'a' + (c >> 4) - 10);
            hex[1] = (char)((c & 0xf) < 0xa ? '0' + (c & 0xf) : 'a' + (c & 0xf) - 10);
            w_bytes(w, hex, 2);
    }
}

// The body of a JSON string. The runs that need no escaping go in one go,
// writing per byte is slow.
static void
w_utf8_body(Writer* w, const char* s, size_t size)
{
    const char* start = s;
    for (size_t i = 0; i < size; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x20 || c == '"' || c == '\\') {
            w_bytes(w, start, s + i - start);
            w_escaped_byte(w, c);
            start = s + i + 1;
        }
    }
    w_bytes(w, start, s + size - start);
}

static PyObject*
json_dumps(PyObject* obj)
{
    PyObject* dumps = PyObject_GetAttrString(json_module, "dumps");
    if (dumps == NULL) {
        return NULL;
    }
    PyObject* dumped = PyObject_CallOneArg(dumps, obj);
    Py_DECREF(dumps);
    return dumped;
}

// json.dumps(obj), for everything the fast paths below don't cover. With
// `unquoted` the quotes of the top-level string are stripped, so the result
// can be embedded as a string body.
static void
w_dumps(Writer* w, PyObject* obj, int unquoted)
{
    if (w->failed) {
        return;
    }
    PyObject* dumped = json_dumps(obj);
    if (dumped == NULL) {
        w->failed = 1;
        return;
    }
    Py_ssize_t size = 0;
    const char* s = PyUnicode_AsUTF8AndSize(dumped, &size);
    if (s == NULL || (unquoted && size < 2)) {
        // A quoted result is always at least two bytes; fail cleanly rather
        // than corrupt the output
        if (s != NULL) {
            PyErr_SetString(PyExc_SystemError, "snaptrace: unexpected json.dumps() result");
        }
        w->failed = 1;
    } else if (unquoted) {
        w_bytes(w, s + 1, (size_t)size - 2);
    } else {
        w_bytes(w, s, (size_t)size);
    }
    Py_DECREF(dumped);
}

// The body of a JSON string from a Python string. Strings that can't be
// encoded to UTF-8 (lone surrogates) go through json.dumps(), which escapes
// them the same way.
static void
w_str(Writer* w, PyObject* obj)
{
    if (w->failed) {
        return;
    }
    if (!PyUnicode_Check(obj)) {
        W_LIT(w, "<unknown>");
        return;
    }
    Py_ssize_t size = 0;
    const char* s = PyUnicode_AsUTF8AndSize(obj, &size);
    if (s == NULL) {
        PyErr_Clear();
        w_dumps(w, obj, 1);
        return;
    }
    w_utf8_body(w, s, (size_t)size);
}

// The body of a JSON string from a C string. C strings like ml_name may not
// be valid UTF-8, so non-ASCII ones are decoded with the replace error
// handler first.
static void
w_cstr(Writer* w, const char* s)
{
    size_t size = strlen(s);
    for (size_t i = 0; i < size; i++) {
        if ((unsigned char)s[i] >= 0x80) {
            PyObject* obj = PyUnicode_DecodeUTF8(s, (Py_ssize_t)size, "replace");
            if (obj == NULL) {
                w->failed = 1;
                return;
            }
            w_str(w, obj);
            Py_DECREF(obj);
            return;
        }
    }
    w_utf8_body(w, s, size);
}

static void
w_json(Writer* w, PyObject* obj);

// A JSON value. This covers the shapes the tracer itself stores; anything
// else falls back to json.dumps(), so the output always matches it. The
// containers are iterated in a critical section: on free-threaded builds
// another thread may mutate the user's dicts and lists while dump runs.
static void
w_json_value(Writer* w, PyObject* obj)
{
    if (obj == Py_None) {
        W_LIT(w, "null");
        return;
    }
    if (obj == Py_True) {
        W_LIT(w, "true");
        return;
    }
    if (obj == Py_False) {
        W_LIT(w, "false");
        return;
    }
    if (PyUnicode_CheckExact(obj)) {
        W_LIT(w, "\"");
        w_str(w, obj);
        W_LIT(w, "\"");
        return;
    }
    if (PyLong_CheckExact(obj)) {
        long long v = PyLong_AsLongLong(obj);
        if (v == -1 && PyErr_Occurred()) {
            // Doesn't fit in a long long; json.dumps() writes the full digits
            PyErr_Clear();
            w_dumps(w, obj, 0);
        } else {
            w_int(w, v);
        }
        return;
    }
    if (PyFloat_CheckExact(obj)) {
        double d = PyFloat_AsDouble(obj);
        if (Py_IS_NAN(d) || Py_IS_INFINITY(d)) {
            // json.dumps() writes NaN/Infinity, repr() doesn't
            w_dumps(w, obj, 0);
            return;
        }
        // The same float format json.dumps() uses
        char* s = PyOS_double_to_string(d, 'r', 0, Py_DTSF_ADD_DOT_0, NULL);
        if (s == NULL) {
            w->failed = 1;
            return;
        }
        w_bytes(w, s, strlen(s));
        PyMem_Free(s);
        return;
    }
    if (PyList_CheckExact(obj) || PyTuple_CheckExact(obj)) {
        W_LIT(w, "[");
        Py_BEGIN_CRITICAL_SECTION(obj);
        for (Py_ssize_t i = 0; !w->failed; i++) {
            PyObject* item;
            // Another thread may append to or shrink the list, so the size
            // is re-read on every iteration
            if (PyList_CheckExact(obj)) {
                if (i >= PyList_GET_SIZE(obj)) {
                    break;
                }
                item = PyList_GET_ITEM(obj, i);
            } else {
                if (i >= PyTuple_GET_SIZE(obj)) {
                    break;
                }
                item = PyTuple_GET_ITEM(obj, i);
            }
            if (i > 0) {
                W_LIT(w, ",");
            }
            w_json(w, item);
        }
        Py_END_CRITICAL_SECTION();
        W_LIT(w, "]");
        return;
    }
    if (PyDict_CheckExact(obj)) {
        PyObject* key = NULL;
        PyObject* value = NULL;
        Py_ssize_t pos = 0;
        int str_keys = 1;
        Py_BEGIN_CRITICAL_SECTION(obj);
        // All keys have to be str before anything is written, so a dict with
        // other keys can still fall back to json.dumps(), which converts them
        while (PyDict_Next(obj, &pos, &key, &value)) {
            if (!PyUnicode_CheckExact(key)) {
                str_keys = 0;
                break;
            }
        }
        if (str_keys) {
            W_LIT(w, "{");
            pos = 0;
            int first = 1;
            while (PyDict_Next(obj, &pos, &key, &value)) {
                if (w->failed) {
                    break;
                }
                if (first) {
                    first = 0;
                } else {
                    W_LIT(w, ",");
                }
                w_json(w, key);
                W_LIT(w, ":");
                w_json(w, value);
            }
            W_LIT(w, "}");
        } else {
            w_dumps(w, obj, 0);
        }
        Py_END_CRITICAL_SECTION();
        return;
    }
    w_dumps(w, obj, 0);
}

static void
w_json(Writer* w, PyObject* obj)
{
    if (w->failed) {
        return;
    }
    // Cycles and very deep values raise instead of overflowing the C stack
    if (Py_EnterRecursiveCall(" in dump()")) {
        w->failed = 1;
        return;
    }
    w_json_value(w, obj);
    Py_LeaveRecursiveCall();
}

// Per-dump state shared by the event writers
typedef struct {
    Writer w;
    unsigned long pid;
    PyObject* functions;   // name -> [filename, lineno], or None for raw events
    PyObject* code_dict;  // code objects already in functions
    PyObject* task_dict;  // asyncio task -> name, NULL unless LOG_ASYNC
    unsigned long metadata_count;  // process and thread name events written
    int in_writer;  // the caller is in enter_writer(), not controlling the tracer
    // Direct-mapped cache of the code objects already in functions, so the
    // hot path is a pointer compare instead of a dict lookup
    PyCodeObject* code_cache[1024];
} Dump;

static PyObject*
get_asyncio_task_name(PyObject* task)
{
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

// Remember the task the first time it's seen, so its thread name can be
// written at the end of the dump
static void
add_task_name(Dump* d, PyObject* task)
{
    int contains = PyDict_Contains(d->task_dict, task);
    if (contains < 0) {
        d->w.failed = 1;
        return;
    }
    if (contains > 0) {
        return;
    }
    PyObject* name = get_asyncio_task_name(task);
    if (name == NULL) {
        d->w.failed = 1;
        return;
    }
    if (PyDict_SetItem(d->task_dict, task, name) < 0) {
        d->w.failed = 1;
    }
    Py_DECREF(name);
}

// Record name -> [filename, lineno] for a completed Python function,
// formatting the event name once for the source map.
static void
record_function(Dump* d, PyCodeObject* code)
{
    if (PyDict_SetItem(d->code_dict, (PyObject*)code, Py_None) < 0) {
        d->w.failed = 1;
        return;
    }
    if (!PyUnicode_Check(code->co_qualname) || !PyUnicode_Check(code->co_filename)) {
        // The source map drops names it can't resolve to a file
        return;
    }
    PyObject* name = PyUnicode_FromFormat(
            "%U (%U:%d)",
            code->co_qualname, code->co_filename, code->co_firstlineno);
    if (name == NULL) {
        d->w.failed = 1;
        return;
    }
    PyObject* lineno = PyLong_FromLong(code->co_firstlineno);
    if (lineno == NULL) {
        Py_DECREF(name);
        d->w.failed = 1;
        return;
    }
    PyObject* loc = Py_BuildValue("[OO]", code->co_filename, lineno);
    Py_DECREF(lineno);
    if (loc == NULL || PyDict_SetItem(d->functions, name, loc) < 0) {
        Py_XDECREF(loc);
        Py_DECREF(name);
        d->w.failed = 1;
        return;
    }
    Py_DECREF(loc);
    Py_DECREF(name);
}

// The body of a FEE event name: "qualname (file:lineno)" for Python
// functions, the module/type/method pieces for C functions
static void
write_fee_name(Writer* w, struct EventNode* node)
{
    NodeType type = get_node_type(node);
    if (type == PY_CALL_NODE || type == PY_RETURN_NODE) {
        PyCodeObject* code = node->data.fee.code;
        w_str(w, code->co_qualname);
        W_LIT(w, " (");
        w_str(w, code->co_filename);
        W_LIT(w, ":");
        w_int(w, code->co_firstlineno);
        W_LIT(w, ")");
    } else {
        PyObject* owner = node->data.fee.owner;
        if (owner) {
            if (PyType_Check(owner)) {
                w_cstr(w, ((PyTypeObject*)owner)->tp_name);
            } else {
                w_str(w, owner);
            }
            W_LIT(w, ".");
        }
        w_cstr(w, node->data.fee.ml_name);
    }
}

// One trace event. The caller wrote the array elements before this one, so
// every event starts with the comma that separates them.
static void
write_event(Dump* d, struct EventNode* node)
{
    Writer* w = &d->w;
    unsigned long tid = node->tid;
    NodeType type = get_node_type(node);

    // Async tasks get their own fake thread id, made up from the task object
    if (d->task_dict != NULL && type <= C_RETURN_NODE && node->data.fee.asyncio_task != NULL) {
        tid = (unsigned long)(((uintptr_t)node->data.fee.asyncio_task) & 0xffffff);
        add_task_name(d, node->data.fee.asyncio_task);
    }

    if (type == RAW_NODE) {
        W_LIT(w, ",");
        // The raw dict carries its own fields, including "ts". The pid and
        // tid are set on a copy, the dict could be the caller's.
        PyObject* dict = PyDict_Copy(node->data.raw);
        PyObject* py_pid = PyLong_FromUnsignedLong(d->pid);
        PyObject* py_tid = PyLong_FromUnsignedLong(node->tid);
        if (dict == NULL || py_pid == NULL || py_tid == NULL ||
                PyDict_SetItemString(dict, "pid", py_pid) < 0 ||
                PyDict_SetItemString(dict, "tid", py_tid) < 0) {
            Py_XDECREF(dict);
            Py_XDECREF(py_pid);
            Py_XDECREF(py_tid);
            d->w.failed = 1;
            return;
        }
        w_json(w, dict);
        Py_DECREF(py_pid);
        Py_DECREF(py_tid);
        // Raw X events are functions the tracer can't see into; record the
        // name so the Python writer can resolve it to a file
        PyObject* ph = PyDict_GetItemString(dict, "ph");
        if (ph != NULL && PyUnicode_CheckExact(ph) &&
                PyUnicode_CompareWithASCIIString(ph, "X") == 0) {
            PyObject* name = PyDict_GetItemString(dict, "name");
            if (name != NULL && PyUnicode_CheckExact(name)) {
                int contains = PyDict_Contains(d->functions, name);
                if (contains < 0 || (contains == 0 && PyDict_SetItem(d->functions, name, Py_None) < 0)) {
                    d->w.failed = 1;
                }
            }
        }
        Py_DECREF(dict);
        return;
    }

    W_LIT(w, ",{\"pid\":");
    w_int(w, (long long)d->pid);
    W_LIT(w, ",\"tid\":");
    w_int(w, (long long)tid);
    W_LIT(w, ",\"ts\":");
    w_us(w, system_ts_to_ns(get_node_ts(node)));
    W_LIT(w, ",");

    switch (type) {
    case PY_CALL_NODE:
    case PY_RETURN_NODE:
    case C_CALL_NODE:
    case C_RETURN_NODE:
        if (type == PY_CALL_NODE || type == C_CALL_NODE) {
            W_LIT(w, "\"ph\":\"B\",\"cat\":\"FEE\",\"name\":\"");
        } else {
            W_LIT(w, "\"ph\":\"X\",\"cat\":\"FEE\",\"dur\":");
            w_us(w, dur_ts_to_ns(node->data.fee.dur));
            W_LIT(w, ",\"name\":\"");
        }
        write_fee_name(w, node);
        W_LIT(w, "\"");
        if ((type == PY_CALL_NODE || type == PY_RETURN_NODE) && node->data.fee.args) {
            PyObject* func_args = node->data.fee.args;
            PyObject* retval = NULL;
            if (PyTuple_Check(func_args)) {
                retval = PyTuple_GET_ITEM(func_args, 1);
                func_args = PyTuple_GET_ITEM(func_args, 0);
            } else if (!PyDict_Check(func_args)) {
                retval = func_args;
                func_args = Py_None;
            }
            W_LIT(w, ",\"args\":");
            if (!retval) {
                w_json(w, func_args);
            } else if (func_args == Py_None) {
                W_LIT(w, "{\"return_value\":");
                w_json(w, retval);
                W_LIT(w, "}");
            } else {
                // Merge into a copy, dump() doesn't change the events
                PyObject* merged = PyDict_Copy(func_args);
                if (merged == NULL || PyDict_SetItemString(merged, "return_value", retval) < 0) {
                    Py_XDECREF(merged);
                    d->w.failed = 1;
                    return;
                }
                w_json(w, merged);
                Py_DECREF(merged);
            }
        }
        if (type == PY_RETURN_NODE) {
            // Record where the completed Python function is defined, once
            // per code object
            PyCodeObject* code = node->data.fee.code;
            PyCodeObject** cache_slot = &d->code_cache[((uintptr_t)code >> 4) & (1024 - 1)];
            if (*cache_slot != code) {
                *cache_slot = code;
                if (!PyDict_Contains(d->code_dict, (PyObject*)code)) {
                    record_function(d, code);
                }
            }
        }
        break;
    case INSTANT_NODE:
        W_LIT(w, "\"ph\":\"i\",\"cat\":\"INSTANT\",\"name\":\"");
        w_str(w, node->data.instant.name);
        W_LIT(w, "\",\"args\":");
        w_json(w, node->data.instant.args);
        W_LIT(w, ",\"s\":\"");
        w_str(w, node->data.instant.scope);
        W_LIT(w, "\"");
        break;
    case COUNTER_NODE:
        W_LIT(w, "\"ph\":\"C\",\"name\":\"");
        w_str(w, node->data.counter.name);
        W_LIT(w, "\",\"args\":");
        w_json(w, node->data.counter.args);
        break;
    case OBJECT_NODE:
        W_LIT(w, "\"ph\":\"");
        w_str(w, node->data.object.ph);
        W_LIT(w, "\",\"id\":\"");
        w_str(w, node->data.object.id);
        W_LIT(w, "\",\"name\":\"");
        w_str(w, node->data.object.name);
        W_LIT(w, "\"");
        if (node->data.object.args != Py_None) {
            W_LIT(w, ",\"args\":");
            w_json(w, node->data.object.args);
        }
        break;
    default:
        PyErr_SetString(PyExc_SystemError, "snaptrace: unknown node type in dump()");
        d->w.failed = 1;
        return;
    }
    W_LIT(w, "}");
}

// {"ph":"M","pid":P,"tid":T,"name":"<kind>","args":{"name":V}}. The caller
// writes the array separator, so the process_name event can go without one.
static void
write_meta(Writer* w, unsigned long pid, unsigned long tid, const char* kind, PyObject* value)
{
    W_LIT(w, "{\"ph\":\"M\",\"pid\":");
    w_int(w, (long long)pid);
    W_LIT(w, ",\"tid\":");
    w_int(w, (long long)tid);
    W_LIT(w, ",\"name\":\"");
    w_cstr(w, kind);
    W_LIT(w, "\",\"args\":{\"name\":\"");
    w_str(w, value);
    W_LIT(w, "\"}}");
}

// Like begin_release() and end_release(). A writer doesn't need them, and can't
// use them as another thread can control the tracer
static inline void
dump_begin_release(Dump* d)
{
    if (!d->in_writer) {
        begin_release();
    }
}

static inline void
dump_end_release(Dump* d)
{
    if (!d->in_writer) {
        end_release();
    }
}

// Start a dump to a binary writable object. Return -1 on error
static int
dump_begin(Dump* d, TracerObject* self, PyObject* file, long pid, PyObject* process_name)
{
    int log_async = CHECK_FLAG(self->check_flags, SNAPTRACE_LOG_ASYNC);

    if (!PyUnicode_Check(process_name)) {
        PyErr_SetString(PyExc_TypeError, "process_name must be a string");
        return -1;
    }
    d->pid = (unsigned long)pid;
    d->w.write = PyObject_GetAttrString(file, "write");
    if (d->w.write == NULL) {
        return -1;
    }
    d->functions = PyDict_New();
    d->code_dict = PyDict_New();
    if (log_async) {
        d->task_dict = PyDict_New();
    }
    if (d->functions == NULL || d->code_dict == NULL || (log_async && d->task_dict == NULL)) {
        Py_XDECREF(d->functions);
        Py_XDECREF(d->code_dict);
        Py_XDECREF(d->task_dict);
        Py_DECREF(d->w.write);
        return -1;
    }
    return 0;
}

// The process_name event opens the array, so it has no separator.
static void
write_process_meta(Dump* d, PyObject* process_name)
{
    write_meta(&d->w, d->pid, d->pid, "process_name", process_name);

    W_LIT(&d->w, ",{\"ph\":\"M\",\"pid\":");
    w_int(&d->w, (long long)d->pid);
    W_LIT(&d->w, ",\"tid\":");
    w_int(&d->w, (long long)d->pid);
    W_LIT(&d->w, ",\"name\":\"process_sort_index\",\"args\":{\"sort_index\":");
    w_int(&d->w, (long long)d->pid);
    W_LIT(&d->w, "}}");
    d->metadata_count += 2;
}

static void
write_thread_name(Dump* d, unsigned long tid, PyObject* name)
{
    W_LIT(&d->w, ",");
    write_meta(&d->w, d->pid, tid, "thread_name", name);
    d->metadata_count += 1;
}

// Write the events in buffer from head_idx to tail_idx and return how many
// there are. Consuming empties them whether the dump succeeds or not: the
// events that were already written are gone, so the unwritten ones can't be
// kept
static unsigned long
write_events(Dump* d, struct EventNode* buffer, long buffer_size, long head_idx, long tail_idx, int consume)
{
    struct EventNode* curr = buffer + head_idx;
    unsigned long counter = 0;

    while (curr != buffer + tail_idx) {
        if (!d->w.failed) {
            write_event(d, curr);
        }
        // Writing is not in the release, as a SIGTERM handler can run in it and
        // has to save the trace
        if (consume) {
            dump_begin_release(d);
            clear_node(curr);
            dump_end_release(d);
        }
        curr = curr + 1;
        if (curr == buffer + buffer_size) {
            curr = buffer;
        }
        counter += 1;
    }
    return counter;
}

// The async tasks get their thread names last
static void
write_task_names(Dump* d)
{
    PyObject* key = NULL;
    PyObject* value = NULL;
    Py_ssize_t pos = 0;

    if (d->task_dict != NULL) {
        while (!d->w.failed && PyDict_Next(d->task_dict, &pos, &key, &value)) {
            write_thread_name(d, (unsigned long)(((uintptr_t)key) & 0xffffff), value);
        }
    }
}

// Return what dump() returns
static PyObject*
dump_end(Dump* d, int overflowed, unsigned long counter)
{
    PyObject* result = NULL;

    // These can have the last references to the tasks and the code
    dump_begin_release(d);
    Py_XDECREF(d->task_dict);
    Py_XDECREF(d->code_dict);
    dump_end_release(d);
    Py_XDECREF(d->w.write);
    if (!d->w.failed) {
        result = Py_BuildValue("{s:O,s:k,s:k,s:O}",
                "overflow", overflowed ? Py_True : Py_False,
                "total_entries", counter,
                "event_count", counter + d->metadata_count,
                "functions", d->functions);
    }
    Py_XDECREF(d->functions);
    return result;
}

static int
is_buffer_full(long buffer_size, long head_idx, long tail_idx)
{
    return ((tail_idx + 1) % buffer_size) == head_idx;
}

// dump() writes the elements of the trace event array, comma-separated, to
// any binary writable object, and returns a dict with the report metadata:
//   {"overflow": bool, "total_entries": int, "event_count": int,
//    "functions": {name: [filename, lineno]}}
// The caller passes the pid and the process name, and is responsible for the
// surrounding "traceEvents" array and the report header/footer. The events
// are written in order: the process metadata, the thread names, then the
// events and the async task names.
// The buffer is emptied, unless consume is false.
PyObject*
tracer_dump(TracerObject* self, PyObject* args, PyObject* kw)
{
    PyObject* file = NULL;
    static char* kwlist[] = {"f", "pid", "process_name", "consume", NULL};
    // SNAPTRACE_THREAD_PROTECT_START/END delimit a C scope, everything used
    // after or inside them is declared here
    Dump d = {0};
    long pid = 0;
    PyObject* process_name = NULL;
    struct MetadataNode* metadata_node = NULL;
    unsigned long counter = 0;
    int overflowed = 0;
    int consume = 1;

    if (!PyArg_ParseTupleAndKeywords(args, kw, "OlO|p", kwlist, &file, &pid, &process_name, &consume)) {
        return NULL;
    }
    if (check_stopped(self) < 0) {
        return NULL;
    }
    if (dump_begin(&d, self, file, pid, process_name) < 0) {
        return NULL;
    }

    SNAPTRACE_THREAD_PROTECT_START(&snaptrace_mutex);
    overflowed = is_buffer_full(self->buffer_size, self->buffer_head_idx, self->buffer_tail_idx);
    write_process_meta(&d, process_name);
    for (metadata_node = self->metadata_head; metadata_node; metadata_node = metadata_node->next) {
        write_thread_name(&d, metadata_node->tid, metadata_node->name);
    }
    counter = write_events(&d, self->buffer, self->buffer_size,
            self->buffer_head_idx, self->buffer_tail_idx, consume);
    if (consume) {
        self->buffer_tail_idx = self->buffer_head_idx;
    }
    write_task_names(&d);
    w_flush(&d.w);
    SNAPTRACE_THREAD_PROTECT_END();

    return dump_end(&d, overflowed, counter);
}

// Like dump(), but while tracing in streaming mode: the writers get an empty
// buffer, then this dumps the previous one without blocking them. Returns None
// without writing anything if the tracer is not collecting, there are no
// events or code run by the tracer calls it.
PyObject*
tracer_dump_and_swap(TracerObject* self, PyObject* args)
{
    PyObject* file = NULL;
    Dump d = {0};
    long pid = 0;
    PyObject* process_name = NULL;
    struct ThreadInfo* info = NULL;
    RetiredBuffer retired = {0};
    PyObject* result = NULL;
    int all_names = 0;

    if (!PyArg_ParseTuple(args, "OlOp", &file, &pid, &process_name, &all_names)) {
        return NULL;
    }
    if (!CHECK_FLAG(self->check_flags, SNAPTRACE_STREAMING)) {
        PyErr_SetString(PyExc_RuntimeError, "VizTracer is not in streaming mode");
        return NULL;
    }

    // As a writer, the Python code this runs, like __del__(), isn't traced and
    // can't control the tracer
    int entered = enter_writer(self, &info);
    if (entered < 0) {
        return NULL;
    }
    if (!entered) {
        Py_RETURN_NONE;
    }
    d.in_writer = 1;
    if (dump_begin(&d, self, file, pid, process_name) < 0) {
        exit_writer(info);
        return NULL;
    }
    if (swap_buffer(self, &retired, all_names) < 0) {
        d.w.failed = 1;
        dump_end(&d, 0, 0);
        exit_writer(info);
        return NULL;
    }

    if (retired.head_idx == retired.tail_idx) {
        d.w.failed = 1;
        dump_end(&d, 0, 0);
        result = Py_NewRef(Py_None);
    } else {
        write_process_meta(&d, process_name);
        for (Py_ssize_t i = 0; i < PyList_GET_SIZE(retired.thread_names); i++) {
            PyObject* item = PyList_GET_ITEM(retired.thread_names, i);
            write_thread_name(&d, PyLong_AsUnsignedLong(PyTuple_GET_ITEM(item, 0)), PyTuple_GET_ITEM(item, 1));
        }
        unsigned long counter = write_events(&d, retired.nodes, self->buffer_size,
                retired.head_idx, retired.tail_idx, 1);
        write_task_names(&d);
        w_flush(&d.w);
        result = dump_end(&d, is_buffer_full(self->buffer_size, retired.head_idx, retired.tail_idx), counter);
    }
    return_buffer(self, &retired);
    exit_writer(info);
    return result;
}
