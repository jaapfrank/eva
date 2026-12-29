"""Bounded suspend/replay protocol for the existing offline Python executor.

Only host-validated receipts belong in history. A frame is untrusted program
data, never authority, effect proof or task completion. The caller owns current
authorization, STOP, durable subcall identity, budgets and receipt verification.

The serialized ``_call`` stub adapts Hermes' MIT code_execution_tool.py
_UDS_TRANSPORT_HEADER._call at revision 1f502aded81a07fa4127e6a90e06d04271a5b04a.
Socket/token/reconnect dispatch is replaced by exact cached-prefix replay and
one suspended request. See src/vendor/hermes-tool-program for full provenance.
"""
from __future__ import annotations

import json

from eva.application.restricted_steps import runner_source
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import _reject_constant, _unique_object, execution_json_bytes


MAX_SOURCE_BYTES = 16384
MAX_INPUT_BYTES = 32768
MAX_FRAME_BYTES = 16384
INPUT_CONTRACT = "EvaToolProgramInput/v2"
FRAME_CONTRACT = "EvaToolProgramFrame/v1"

_MIT_NOTICE = """MIT License

Copyright (c) 2025 Nous Research

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


class ToolProgramRejected(ValueError):
    """The program, input, replay prefix or executor report is not usable."""


def _encoded(value) -> bytes:
    try:
        return execution_json_bytes(value, context="program")
    except (ValueError, UnicodeError, OverflowError, RecursionError) as error:
        raise ToolProgramRejected("program data is not bounded valid JSON") from error


def build_program_input(input_data, history, *, program: str) -> dict:
    """Copy the original input and exact ordered host receipt outputs."""
    return engine().build_program_input(input_data, history, program)


_BOOTSTRAP = r'''
import hashlib as _hashlib
import io as _io, json as _json, re as _re, sys as _sys

def _encoded(value):
    def valid(item, depth=0):
        if depth>64:raise ValueError("program JSON nesting exceeds bound")
        if item is None or type(item) in (bool,int,float,str):return
        if type(item) is list:
            for child in item:valid(child,depth+1)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for child in item.values():valid(child,depth+1)
            return
        raise ValueError("program data must be JSON values")
    valid(value)
    return _json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")

class _Suspend(BaseException):pass
class _Failure(BaseException):pass
_request=_json.load(_sys.stdin)
if set(_request)!={"contract","input_data","history","program"} or _request["contract"]!="EvaToolProgramInput/v2":
    raise _Failure("program input differs")
if _hashlib.sha256(_request["program"].encode()).hexdigest()!=_PROGRAM_HASH:
    raise _Failure("program differs")
_raw_input=_encoded(_request)
if len(_raw_input)>32768:raise _Failure("program input exceeds bound")
_history=_request["history"]
if type(_history) is not list:raise _Failure("program history differs")
_index=0;_pending=None;_fault=None
# Adapted from Hermes' serialized _call: one request/response at a time.

def _call(tool_name,args):
    global _index,_pending,_fault
    if _pending is not None:raise _Suspend()
    try:
        # Normalize opaque IDs before checking the replay prefix. The host still
        # validates use_connector_tool, the current scope and the exact schema.
        if isinstance(tool_name,str) and type(args) is dict and _re.fullmatch(
            r"(?:configured-catalog-[a-f0-9]{32}|eva-stored-result:[a-f0-9]{64}):[a-f0-9]{64}", tool_name):
            args={"tool_id":tool_name,"arguments_json":_encoded(args).decode("utf-8")}
            tool_name="use_connector_tool"
        if not isinstance(tool_name,str) or _re.fullmatch(r"[a-z][a-z0-9_]{0,119}",tool_name) is None or type(args) is not dict:
            raise ValueError("invalid program call")
        request={"name":tool_name,"arguments":args}
        _encoded(request)
        if _index<len(_history):
            saved=_history[_index]
            if type(saved) is not dict or set(saved)!={"name","arguments","output"} or _encoded(request)!=_encoded({"name":saved["name"],"arguments":saved["arguments"]}):
                raise ValueError("program replay prefix differs")
            result=_json.loads(_encoded(saved["output"]))
            _index+=1
            return result
        _pending={"kind":"call","index":_index,**request}
    except (ValueError,TypeError,UnicodeError,OverflowError,RecursionError):
        _fault="program call or replay prefix differs"
        raise _Failure(_fault)
    raise _Suspend()

def _call_named(name,**arguments):return _call(name,arguments)
class _Output(_io.StringIO):
    def __init__(self):super().__init__();self.bytes=0
    def write(self,value):
        global _fault
        self.bytes+=len(value.encode("utf-8"))
        if self.bytes>_FRAME_LIMIT:
            if _fault is None:_fault="program stdout exceeds bound"
            raise _Failure(_fault)
        return super().write(value)

_output=_Output();_program_error=None
def _print(*args,sep=" ",end="\n"):print(*args,sep=sep,end=end,file=_output)
try:
    run_steps(_request["program"], values={"input_data":_request["input_data"]},
        functions={"print":_print,"eva_tools.call":_call_named,"eva_tools.call_tool":_call})
except _Suspend:pass
except _Failure:
    if _fault!="program stdout exceeds bound":raise
except Exception as error:
    _program_error={"code":"user_exception","hint":type(error).__name__+": "+str(error)[:512]}
if _fault is not None and _fault!="program stdout exceeds bound":raise _Failure(_fault)
if _index!=len(_history):raise _Failure("program did not consume the complete replay prefix")
# Expected local failures are data, never result/effect evidence. Bind them to
# the same complete cached prefix; integrity or incomplete replay stays hard.
if _fault=="program stdout exceeds bound":
    _program_error={"code":"stdout_bound","hint":"Print a short selected result; do not print full receipt or source objects."}
_frame=({"kind":"error",**_program_error} if _program_error is not None else
    _pending if _pending is not None else {"kind":"result","output":_output.getvalue()})
_binding={"contract":"EvaToolProgramFrame/v1","history_length":_index,
    "source_sha256":_hashlib.sha256(open(__file__,"rb").read()).hexdigest(),
    "input_sha256":_hashlib.sha256(_raw_input).hexdigest()}
_frame.update(_binding)
_wire=_encoded(_frame)+b"\n"
if len(_wire)>_FRAME_LIMIT:
    _wire=_encoded({**_binding,"kind":"error","code":"frame_bound",
        "hint":"Encoded output exceeds the frame bound. Print a short selected result."})+b"\n"
_sys.stdout.buffer.write(_wire);_sys.stdout.buffer.flush()
'''


def _assemble(digest: str, max_frame_bytes: int) -> str:
    """Package the exact same offline source and attribution for existing journals."""
    notice = "".join("# " + line + "\n" for line in _MIT_NOTICE.splitlines())
    return (notice + runner_source(compact=True) + "\n_PROGRAM_HASH=" + repr(digest)
              + "\n_FRAME_LIMIT=" + str(max_frame_bytes) + "\n" + _BOOTSTRAP)


def build_program_source(user_source: str, *, max_frame_bytes: int = MAX_FRAME_BYTES) -> str:
    """Bind the fixed worker to validated program text supplied separately via stdin."""
    try:
        return engine().build_program_source(user_source, max_frame_bytes)
    except ToolProgramRejected:
        raise
    except (ValueError, SyntaxError, RecursionError) as error:
        raise ToolProgramRejected("program source is invalid") from error


def _decode_frame(raw: str):
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)


def parse_program_report(report, *, source: str, input_data: dict, image_id: str) -> dict:
    """Return only the bound, untrusted frame. Dispatch still requires host approval."""
    try:
        return engine().parse_program_report(report, source, input_data, image_id)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError) as error:
        raise ToolProgramRejected("program report is unavailable or invalid") from error


__all__ = ["ToolProgramRejected", "build_program_source", "build_program_input", "parse_program_report"]
