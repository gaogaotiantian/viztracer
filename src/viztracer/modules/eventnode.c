// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#include <Python.h>
#include <stdio.h>

#include "pythoncapi_compat.h"
#include "eventnode.h"

void
clear_node(struct EventNode* node) {
    switch (get_node_type(node)) {
    case PY_CALL_NODE:
    case PY_RETURN_NODE:
        // It shares memory with the objects of the other types
        node->data.fee.dur = 0;
        Py_CLEAR(node->data.fee.code);
        Py_CLEAR(node->data.fee.args);
        Py_CLEAR(node->data.fee.asyncio_task);
        break;
    case C_CALL_NODE:
    case C_RETURN_NODE:
        node->data.fee.dur = 0;
        Py_CLEAR(node->data.fee.owner);
        node->data.fee.ml_name = NULL;
        Py_CLEAR(node->data.fee.asyncio_task);
        break;
    case INSTANT_NODE:
        Py_CLEAR(node->data.instant.name);
        Py_CLEAR(node->data.instant.args);
        Py_CLEAR(node->data.instant.scope);
        break;
    case COUNTER_NODE:
        Py_CLEAR(node->data.counter.name);
        Py_CLEAR(node->data.counter.args);
        break;
    case OBJECT_NODE:
        Py_CLEAR(node->data.object.ph);
        Py_CLEAR(node->data.object.id);
        Py_CLEAR(node->data.object.name);
        Py_CLEAR(node->data.object.args);
        break;
    case RAW_NODE:
        Py_CLEAR(node->data.raw);
        break;
    default:
        printf("Unknown Node Type When Clearing!\n");
        exit(1);
    }
}
