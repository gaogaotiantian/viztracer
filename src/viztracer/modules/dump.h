// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#ifndef __SNAPTRACE_DUMP_H__
#define __SNAPTRACE_DUMP_H__

#include <Python.h>

#include "snaptrace.h"

// Everything Tracer.dump() needs; snaptrace.c only registers it
PyObject* tracer_dump(TracerObject* self, PyObject* args, PyObject* kw);

// The task's name as a str, or "Task" if it can't be retrieved. asyncio tasks
// have get_name(), trio tasks have name. Used by load() until it goes away.
PyObject* get_asyncio_task_name(PyObject* task);

#endif
