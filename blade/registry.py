"""Capability registry: the ONE place a BLADE capability is declared so that agents can reach it through the MCP server (`blade mcp`).

Every module (blade/<package>/tools.py) declares its tools with `@tool(...)` and its playbook with `playbook(...)`; `blade/mcp_server.py` turns whatever is
registered here into MCP tools/resources, so a new capability is available to agents as soon as its tools.py is listed in MODULES. This file has no MCP
dependency (tests and the CLI can call `invoke` directly).

A tool is a plain function `fn(run, **args) -> dict` (or `fn(**args)` with needs_run=False). `run` is the Run selected by the optional `run_id` argument
(default: the current run). The docstring is what the agent reads as the tool description, so state what it does, what it returns, and any safety rule.
`moves=True` marks tools that can move hardware (exposed as such to the MCP client). Results are JSON-normalised and saved in the run's outputs/ folder."""
import importlib
import json
import threading
from dataclasses import dataclass
from typing import Callable

MODULES = ["blade.core_tools", "blade.procedures.tools", "blade.analysis.tools", "blade.loop.tools", "blade.history_tools"]     # import paths of the modules that declare tools - add a new capability module here

TOOLS = {}          # name -> Tool
PLAYBOOKS = {}      # module -> Path of its playbook (markdown)
_LOCK = threading.RLock()   # one hardware/run operation at a time; cfg is process-global


@dataclass
class Tool:
    name: str
    module: str
    fn: Callable
    moves: bool
    needs_run: bool

    @property
    def doc(self):
        return (self.fn.__doc__ or self.name).strip()


def tool(module, name=None, moves=False, needs_run=True):
    def deco(fn):
        n = name or fn.__name__
        if n in TOOLS:
            raise ValueError(f"duplicate BLADE tool '{n}'")
        TOOLS[n] = Tool(n, module, fn, moves, needs_run)
        return fn
    return deco


def playbook(module, path):
    PLAYBOOKS[module] = path


def load_modules():
    for m in MODULES:
        importlib.import_module(m)
    return TOOLS


LOCKLESS = ("real_stop", "get_mode")         # must never queue behind a running scan: the operator STOP and the status read


def _plan_ctx(t):
    """In REAL BEAMLINE mode every tool that can move hardware runs inside the instrument's single-plan guard (blade/instrument/hardware.py: plan)."""
    import contextlib
    if t.moves:
        from . import mode
        if mode.is_real():
            return mode.real_instrument().plan(t.name)
    return contextlib.nullcontext()


def invoke(name, run_id=None, **kw):
    """Run a registered tool and return its JSON-safe result (saved to the run's outputs/ when the tool uses a run)."""
    load_modules()
    t = TOOLS[name]
    if name in LOCKLESS:
        return _json(t.fn(**kw))
    with _LOCK, _plan_ctx(t):
        if not t.needs_run:
            return _json(t.fn(**kw))
        from .session import Run
        run = Run.current(run_id)
        res = _json(t.fn(run, **kw))
        run.save_output(name, res)
        return res


def _json(obj):
    return json.loads(json.dumps(obj, default=float))
