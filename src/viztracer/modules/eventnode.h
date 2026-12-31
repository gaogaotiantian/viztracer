// Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
// For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

#ifndef __EVENTNODE_H__
#define __EVENTNODE_H__

#include <Python.h>

// The type is stored in NODE_TYPE_BITS bits, see EventNode
typedef enum _NodeType {
    // A call that has not returned when the tracer stops, without a duration
    PY_CALL_NODE = 0,
    PY_RETURN_NODE = 1,
    C_CALL_NODE = 2,
    C_RETURN_NODE = 3,
    INSTANT_NODE = 4,
    COUNTER_NODE = 5,
    OBJECT_NODE = 6,
    RAW_NODE = 7
} NodeType;

#define NODE_TYPE_BITS 3
#define NODE_TYPE_MASK ((1 << NODE_TYPE_BITS) - 1)

struct FEEData {
    int64_t dur;
    union {
        // PY_CALL_NODE and PY_RETURN_NODE
        struct {
            PyCodeObject* code;
            // The args and the return value, NULL if there are none:
            // a dict: the args
            // a tuple: (args or None, return value)
            // anything else: the return value
            PyObject* args;
        };
        // C_CALL_NODE and C_RETURN_NODE
        struct {
            // What the function belongs to: the module name, or the type of
            // __self__ if it's a method. NULL for a static method. The
            // tp_name of a type is freed with it, so the event keeps the type
            PyObject* owner;
            const char* ml_name;
        };
    };
    PyObject* asyncio_task;
};

struct InstantData {
    PyObject* name;
    PyObject* args;
    PyObject* scope;
};

struct CounterData {
    PyObject* name;
    PyObject* args;
};

struct ObjectData {
    PyObject* name;
    PyObject* args;
    PyObject* id;
    PyObject* ph;
};

// The buffer is an array of these, and touching new memory is a big part of
// the tracing overhead, so keep it small
struct EventNode {
    // The timestamp, shifted to make room for the type in the low bits. It
    // still has 61 bits, enough for many years of uptime
    uint64_t ts_type;
    unsigned long tid;
    union {
        struct FEEData fee;
        struct InstantData instant;
        struct CounterData counter;
        struct ObjectData object;
        PyObject* raw;
    } data;
};

static inline void
set_node_ts_type(struct EventNode* node, int64_t ts, NodeType type)
{
    node->ts_type = ((uint64_t)ts << NODE_TYPE_BITS) | (uint64_t)type;
}

static inline int64_t
get_node_ts(const struct EventNode* node)
{
    return (int64_t)(node->ts_type >> NODE_TYPE_BITS);
}

static inline NodeType
get_node_type(const struct EventNode* node)
{
    return (NodeType)(node->ts_type & NODE_TYPE_MASK);
}

// ==== Functions ====

// Clear the node, release reference 
void clear_node(struct EventNode* node);
#endif
