// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#ifndef __SNAPTRACE_DUMP_H__
#define __SNAPTRACE_DUMP_H__

#include <Python.h>

#include "snaptrace.h"

// Everything Tracer.dump() needs; snaptrace.c only registers it
PyObject* tracer_dump(TracerObject* self, PyObject* args, PyObject* kw);
PyObject* tracer_dump_and_swap(TracerObject* self, PyObject* args);

#endif
