// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#include <Python.h>
#include <time.h>
#include "snaptrace.h"


// Utility functions

void
Print_Py(PyObject* o)
{
    PyObject* repr = PyObject_Repr(o);
    printf("%s\n", PyUnicode_AsUTF8(repr));
    Py_DECREF(repr);
}

void
fprintjson(FILE* fptr, PyObject* obj)
{
    PyObject* json_dumps = PyObject_GetAttrString(json_module, "dumps");
    PyObject* args_str = PyObject_CallOneArg(json_dumps, obj);
    fprintf(fptr, "%s", PyUnicode_AsUTF8(args_str));
    Py_DECREF(json_dumps);
    Py_DECREF(args_str);
}

static void
fputc_utf8(FILE* fptr, Py_UCS4 ch)
{
    if (ch < 0x80) {
        fputc(ch, fptr);
    } else if (ch < 0x800) {
        fputc(0xC0 | (ch >> 6), fptr);
        fputc(0x80 | (ch & 0x3F), fptr);
    } else if (ch < 0x10000) {
        fputc(0xE0 | (ch >> 12), fptr);
        fputc(0x80 | ((ch >> 6) & 0x3F), fptr);
        fputc(0x80 | (ch & 0x3F), fptr);
    } else {
        fputc(0xF0 | (ch >> 18), fptr);
        fputc(0x80 | ((ch >> 12) & 0x3F), fptr);
        fputc(0x80 | ((ch >> 6) & 0x3F), fptr);
        fputc(0x80 | (ch & 0x3F), fptr);
    }
}

// Escape one code point for a JSON string
static void
fprint_escape_char(FILE* fptr, Py_UCS4 ch)
{
    switch (ch) {
        case '\\': fputc('\\', fptr); fputc(ch, fptr); break;
        case '"':  fputc('\\', fptr); fputc(ch, fptr); break;
        case '\b': fputc('\\', fptr); fputc('b', fptr); break;
        case '\f': fputc('\\', fptr); fputc('f', fptr); break;
        case '\n': fputc('\\', fptr); fputc('n', fptr); break;
        case '\r': fputc('\\', fptr); fputc('r', fptr); break;
        case '\t': fputc('\\', fptr); fputc('t', fptr); break;
        default:
            if (ch < 0x20) {
                fprintf(fptr, "\\u%04x", (unsigned int)ch);
            } else if (ch >= 0xD800 && ch <= 0xDFFF) {
                // A lone surrogate can't be encoded to UTF-8, escape it
                // like json.dumps() does so json.load() restores it
                fprintf(fptr, "\\u%04x", (unsigned int)ch);
            } else {
                fputc_utf8(fptr, ch);
            }
    }
}

static void
fprint_escape(FILE* fptr, const char* s, Py_ssize_t size)
{
    // Write the runs that need no escaping in one go, fputc() per byte is slow
    const char* start = s;
    for (Py_ssize_t i = 0; i < size; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x20 || c == '"' || c == '\\') {
            fwrite(start, 1, s + i - start, fptr);
            fprint_escape_char(fptr, c);
            start = s + i + 1;
        }
    }
    fwrite(start, 1, s + size - start, fptr);
}

// Write the content of a Python string as JSON, without the surrounding
// quotes. Lone surrogates can't be encoded to UTF-8, so they are written
// as \udXXX escapes like json.dumps() does. That keeps the output valid
// JSON and json.load() restores the original string.
void
fprintjsonstr(FILE* fptr, PyObject* obj)
{
    if (!PyUnicode_Check(obj)) {
        fputs("<unknown>", fptr);
        return;
    }

    Py_ssize_t size = 0;
    const char* s = PyUnicode_AsUTF8AndSize(obj, &size);
    if (s) {
        fprint_escape(fptr, s, size);
        return;
    }

    PyErr_Clear();
    Py_ssize_t length = PyUnicode_GET_LENGTH(obj);
    for (Py_ssize_t i = 0; i < length; i++) {
        fprint_escape_char(fptr, PyUnicode_ReadChar(obj, i));
    }
}

// Write a C string as JSON, without the surrounding quotes. C strings like
// ml_name may not be valid UTF-8, so non-ASCII ones are decoded with the
// replace error handler first.
void
fprintjsoncstr(FILE* fptr, const char* s)
{
    size_t size = strlen(s);
    for (size_t i = 0; i < size; i++) {
        if ((unsigned char)s[i] >= 0x80) {
            PyObject* obj = PyUnicode_DecodeUTF8(s, size, "replace");
            if (obj) {
                fprintjsonstr(fptr, obj);
                Py_DECREF(obj);
            } else {
                PyErr_Clear();
            }
            return;
        }
    }
    fprint_escape(fptr, s, size);
}
