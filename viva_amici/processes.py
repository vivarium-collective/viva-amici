"""AMICI process-bigraph wrappers.

Real bridge to the AMICI Python package
(https://github.com/AMICI-dev/AMICI): compiles an antimony or SBML model into
AMICI's per-model C++/SWIG extension, then drives the sundials-based ODE
integrator via ``amici.sim.sundials.run_simulation``.

Three wrappers, sharing one compile/load path:

* ``AmiciProcess`` — a time-stepped, delta-emitting Process for composition
  with sibling processes.
* ``AmiciUTCStep`` — a one-shot uniform-time-course Step: SBML path + horizon +
  point count in, a ``{time, columns, values}`` trajectory out. This is the
  shape multi-simulator comparison harnesses (e.g. pbg-biomodels) consume.
* ``AmiciSteadyStateStep`` — a one-shot Step that integrates to steady state
  (AMICI's ``t = inf`` timepoint) and emits the final observable values.

Imports of ``amici`` are lazy so the module stays importable (and editable)
before ``amici`` / ``antimony`` are installed; the import only fires inside
``update()`` / ``_load_model()``.
"""

from __future__ import annotations

import hashlib
import math
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from process_bigraph import Process

from engine_core import SteadyStateStep, UniformTimeCourseStep


def _hash_source(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# species_units (issue #22)                                                   #
#                                                                             #
# AMICI's state vector mixes units: a species with hasOnlySubstanceUnits=     #
# "true" is tracked (and reported) as an AMOUNT, every other species as a     #
# CONCENTRATION. One result therefore silently mixes the two, depending on a  #
# per-species SBML flag the caller usually can't see, so viva-amici disagreed #
# with viva-tellurium / viva-copasi (which hide the same inconsistency) by    #
# the compartment volume. The ``species_units`` config key forces every       #
# species into one unit: ``concentration`` (the default, matching the         #
# siblings) or ``amount``. The compiled AMICI model exposes neither the flag  #
# nor the compartment size, so both are read from the SBML with libsbml and   #
# the conversion (amount = concentration * compartment_size) is applied to    #
# the species values the wrappers report. Reaction fluxes and user-defined    #
# observables are left untouched. Same key name / semantics as the            #
# viva-tellurium (#14) and viva-copasi (#18) siblings.                        #
# --------------------------------------------------------------------------- #

SPECIES_UNITS_CONCENTRATION = "concentration"
SPECIES_UNITS_AMOUNT = "amount"
_VALID_SPECIES_UNITS = (SPECIES_UNITS_CONCENTRATION, SPECIES_UNITS_AMOUNT)


def _species_units(config: dict) -> str:
    """The configured species-output unit policy, validated loudly.

    ``concentration`` (default) or ``amount``; a typo fails here rather than
    silently reporting the wrong thing.
    """
    units = config.get("species_units") or SPECIES_UNITS_CONCENTRATION
    if units not in _VALID_SPECIES_UNITS:
        raise ValueError(
            f"species_units={units!r} is invalid; expected one of "
            f"{_VALID_SPECIES_UNITS}."
        )
    return units


def _as_sbml_text(kind: str, source: str) -> str:
    """Return SBML XML for a ``(kind, source)`` pair from ``_resolve_source``.

    ``sbml`` sources are already SBML text; an ``antimony`` source is converted
    to SBML (antimony is a hard dependency of the compile path anyway).
    """
    if kind == "sbml":
        return source
    import antimony

    antimony.clearPreviousLoads()
    if antimony.loadAntimonyString(source) < 0:
        raise ValueError(f"antimony failed to parse model: {antimony.getLastError()}")
    name = antimony.getModuleNames()[-1]
    return antimony.getSBMLString(name)


def _species_unit_info(kind: str, source: str) -> dict[str, tuple[bool, float]]:
    """Map each SBML species id to ``(has_only_substance_units, compartment_size)``.

    Read with libsbml so the wrappers can convert AMICI's mixed-unit state into
    a single unit. Compartments are assumed constant (the common case, and what
    the siblings assume); a size that is unset, non-finite or zero falls back to
    1.0 so the conversion is a no-op rather than a divide-by-zero.
    """
    import libsbml

    doc = libsbml.readSBMLFromString(_as_sbml_text(kind, source))
    model = doc.getModel()
    if model is None:
        return {}

    sizes: dict[str, float] = {}
    for i in range(model.getNumCompartments()):
        comp = model.getCompartment(i)
        size = comp.getSize() if comp.isSetSize() else 1.0
        if size is None or not math.isfinite(size) or size == 0.0:
            size = 1.0
        sizes[comp.getId()] = float(size)

    info: dict[str, tuple[bool, float]] = {}
    for i in range(model.getNumSpecies()):
        sp = model.getSpecies(i)
        info[sp.getId()] = (
            bool(sp.getHasOnlySubstanceUnits()),
            sizes.get(sp.getCompartment(), 1.0),
        )
    return info


def _to_units(value: float, species_id: str, info: dict, units: str) -> float:
    """Convert one AMICI-native species value into the requested ``units``.

    AMICI reports substance-only species as amounts and all others as
    concentrations; this returns a value consistent across every species.
    Non-species columns (e.g. reaction fluxes) are left unchanged.
    """
    flag_size = info.get(species_id)
    if flag_size is None:
        return value
    substance_only, size = flag_size
    if units == SPECIES_UNITS_CONCENTRATION:
        # Native substance-only value is an amount -> divide by volume.
        return value / size if substance_only else value
    # amount: native ordinary-species value is a concentration -> multiply.
    return value if substance_only else value * size


def _from_units(value: float, species_id: str, info: dict, units: str) -> float:
    """Inverse of :func:`_to_units`: ``units`` back to the AMICI-native value.

    Used by the Process to translate store values (held in ``units``) into the
    native initial state AMICI integrates from.
    """
    flag_size = info.get(species_id)
    if flag_size is None:
        return value
    substance_only, size = flag_size
    if units == SPECIES_UNITS_CONCENTRATION:
        # Store holds a concentration; native substance-only value is an amount.
        return value * size if substance_only else value
    # amount: store holds an amount; native ordinary value is a concentration.
    return value if substance_only else value / size


# --------------------------------------------------------------------------- #
# Shared compile / load helpers — used by AmiciProcess and the one-shot Steps. #
# --------------------------------------------------------------------------- #


def _resolve_source(config: dict) -> tuple[str, str]:
    """Return ``(kind, source_text)`` for the configured model.

    ``kind`` is ``"antimony"`` or ``"sbml"``. Exactly one of
    ``antimony`` / ``sbml`` / ``sbml_file`` must be set.
    """
    ant = config.get("antimony") or ""
    sbml = config.get("sbml") or ""
    sbml_file = config.get("sbml_file") or ""
    provided = [bool(ant), bool(sbml), bool(sbml_file)]
    if sum(provided) != 1:
        raise ValueError(
            "AmiciProcess requires exactly one of config['antimony'], "
            "config['sbml'], or config['sbml_file']."
        )
    if ant:
        return "antimony", ant
    if sbml:
        return "sbml", sbml
    # SBML files frequently carry non-ASCII metadata (µ, °, accented names);
    # read as UTF-8 rather than the platform default (ascii under a C locale).
    return "sbml", Path(sbml_file).read_text(encoding="utf-8")


def _compile_model(
    kind: str, source: str, model_id: str, model_dir: Path, verbose: bool
) -> None:
    if kind == "antimony":
        from amici.importers.antimony import antimony2amici

        antimony2amici(
            source, model_name=model_id, output_dir=str(model_dir), verbose=verbose,
        )
        return

    # SBML: a filesystem path is compiled directly; an inline string is
    # written to a temp file first. The temp file must live OUTSIDE model_dir:
    # AMICI's sbml2amici refuses to compile into an output directory that holds
    # any file it did not create (a stray ``model.sbml`` triggers
    # "The directory contains files that were not created by AMICI"), so the
    # SBML cannot sit next to the generated extension.
    from amici import SbmlImporter

    tmp_sbml = None
    if os.path.isfile(source):
        sbml_path = source
    else:
        fd, sbml_path = tempfile.mkstemp(suffix=".sbml")
        os.close(fd)
        Path(sbml_path).write_text(source, encoding="utf-8")
        tmp_sbml = sbml_path
    try:
        importer = SbmlImporter(sbml_path)
        importer.sbml2amici(
            model_name=model_id, output_dir=str(model_dir), verbose=verbose,
        )
    finally:
        if tmp_sbml is not None:
            os.unlink(tmp_sbml)


def _load_model(config: dict):
    """Compile (if needed) and load the AMICI model module for ``config``.

    Returns ``(module, model)``. The compiled extension is cached under
    AMICI's per-model dir, so repeated calls for the same source are fast.
    """
    # NB: the model's swig-generated __init__.py references
    # ``amici.sim.sundials`` as an attribute on the ``amici`` package, so that
    # submodule must be imported before loading the model module.
    import amici
    import amici.sim.sundials  # noqa: F401  -- ensures attribute resolves
    from amici import import_model_module

    kind, source = _resolve_source(config)
    model_id = config.get("model_id") or f"amici_{kind}_{_hash_source(source)}"

    model_dir = config.get("model_dir") or str(amici.get_model_dir(model_id))
    model_dir_p = Path(model_dir)
    model_dir_p.mkdir(parents=True, exist_ok=True)

    # An aborted compile (e.g. ninja missing) can leave the model dir with a
    # ``__init__.py`` but no built extension module, which then fails to import.
    # Treat "compiled" as "the extension actually loads", and recompile once
    # (after clearing the poisoned dir) if it doesn't — so a half-written cache
    # self-heals instead of failing every subsequent run.
    def _build():
        _compile_model(
            kind, source, model_id, model_dir_p,
            verbose=not config.get("quiet_compile", True),
        )

    compiled_init = model_dir_p / model_id / "__init__.py"
    if not compiled_init.is_file():
        _build()

    try:
        mod = import_model_module(model_id, str(model_dir_p))
    except (ModuleNotFoundError, ImportError):
        # Poisoned cache from an interrupted build — wipe and recompile once.
        shutil.rmtree(model_dir_p / model_id, ignore_errors=True)
        _build()
        mod = import_model_module(model_id, str(model_dir_p))
    return mod, mod.get_model()


def _configure_solver(solver, config: dict) -> None:
    """Apply the common CVODES knobs to an AMICI solver (version-tolerant)."""
    rtol = float(config.get("rtol", 1e-8))
    atol = float(config.get("atol", 1e-16))
    max_steps = int(config.get("max_steps", 10000))
    for setter, value in (
        ("set_relative_tolerance", rtol),
        ("set_absolute_tolerance", atol),
        ("set_max_steps", max_steps),
    ):
        fn = getattr(solver, setter, None)
        if fn is not None:
            fn(value)


# Solver-knob config keys shared by the one-shot Steps (and AmiciProcess).
_SOLVER_CONFIG_SCHEMA = {
    "model_id": {"_type": "string", "_default": ""},
    "model_dir": {"_type": "string", "_default": ""},
    "rtol": {"_type": "float", "_default": 1e-8},
    "atol": {"_type": "float", "_default": 1e-16},
    "max_steps": {"_type": "integer", "_default": 10000},
    "quiet_compile": {"_type": "boolean", "_default": True},
    # Species-output units (issue #22): 'concentration' (default) or 'amount'.
    # Hides AMICI's per-species mix of amounts (hasOnlySubstanceUnits) and
    # concentrations; matches the viva-tellurium / viva-copasi siblings.
    "species_units": {"_type": "string", "_default": SPECIES_UNITS_CONCENTRATION},
}


class AmiciProcess(Process):
    """Time-stepped ODE simulation via AMICI.

    Each ``update(state, interval)`` integrates the underlying model from the
    current state (read from the input ``states`` port) for ``interval`` time
    units using AMICI's sundials backend, then emits per-species deltas on
    the output ``states`` port and per-observable deltas on ``observables``.
    Free parameters and fixed parameters can be driven by sibling processes
    via the input ``parameters`` / ``fixed_parameters`` ports.

    Bare ``map[string,float]`` outputs (not ``overwrite[...]``) so updates
    compose additively with sibling processes — a kinetic perturbation, a
    bolus dose, or a calibration offset can all write the same store.
    """

    config_schema = {
        # Antimony source code, OR an SBML XML string, OR a filesystem path.
        # Exactly one of ``antimony`` / ``sbml`` / ``sbml_file`` is required.
        "antimony": {"_type": "string", "_default": ""},
        "sbml": {"_type": "string", "_default": ""},
        "sbml_file": {"_type": "string", "_default": ""},
        **_SOLVER_CONFIG_SCHEMA,
    }

    def __init__(self, config: dict | None = None, core: Any = None):
        super().__init__(config=config, core=core)
        self._mod = None
        self._model = None
        self._solver = None
        # Bigraph-side names are the clean human-readable ones AMICI exposes
        # via ``get_*_names()`` (e.g. ``k``); AMICI internally identifies
        # parameters by prefixed ids (e.g. ``amici_k``) but its setters are
        # positional, so we only need the ordered name lists.
        self._state_ids: list[str] = []
        self._free_param_names: list[str] = []
        self._fixed_param_names: list[str] = []
        self._obs_ids: list[str] = []
        # {species_id: (has_only_substance_units, compartment_size)} for the
        # species_units conversion (issue #22); filled at compile time.
        self._species_info: dict[str, tuple[bool, float]] = {}
        # Deltas are emitted relative to the value we returned last step;
        # for observables (a derived signal) we cache the previous reading.
        self._prev_obs: dict[str, float] = {}
        self._compiled = False

    # ------------------------------------------------------------------ ports

    def inputs(self) -> dict[str, str]:
        # Every input is something a sibling process could plausibly write
        # to this model: the current absolute state of each species, a
        # current setting for each free/fixed parameter (controllers,
        # calibrators), or an external override. Defaults come from the
        # compiled model via initial_state().
        return {
            "states": "map[string,float]",
            "parameters": "map[string,float]",
            "fixed_parameters": "map[string,float]",
        }

    def outputs(self) -> dict[str, str]:
        # Bare map[string,float] so a sibling growth/dose/division process
        # can also contribute to the same store. Each value is a delta
        # versus what the store currently holds.
        return {
            "states": "map[string,float]",
            "observables": "map[string,float]",
        }

    # --------------------------------------------------------- initialization

    def initial_state(self) -> dict[str, Any]:
        self._ensure_compiled()
        units = _species_units(self.config)
        x0 = list(self._model.get_initial_state())
        free_params = list(self._model.get_free_parameters())
        fixed_params = list(self._model.get_fixed_parameters())
        return {
            "states": {
                sid: _to_units(float(x0[i]), sid, self._species_info, units)
                for i, sid in enumerate(self._state_ids)
            },
            "parameters": {
                name: float(free_params[i])
                for i, name in enumerate(self._free_param_names)
            },
            "fixed_parameters": {
                name: float(fixed_params[i])
                for i, name in enumerate(self._fixed_param_names)
            },
        }

    # ------------------------------------------------------------- compile +

    def _ensure_compiled(self) -> None:
        if self._compiled:
            return

        self._mod, self._model = _load_model(self.config)
        self._solver = self._model.create_solver()
        _configure_solver(self._solver, self.config)

        self._state_ids = list(self._model.get_state_ids())
        self._free_param_names = list(self._model.get_free_parameter_names())
        self._fixed_param_names = list(self._model.get_fixed_parameter_names())
        self._obs_ids = list(self._model.get_observable_ids())
        self._prev_obs = {oid: 0.0 for oid in self._obs_ids}
        # Per-species substance-units flag + compartment size for species_units
        # conversion (issue #22). Read from the SBML, which AMICI doesn't expose.
        self._species_info = _species_unit_info(*_resolve_source(self.config))
        self._compiled = True

    # ----------------------------------------------------------------- update

    def update(self, state: dict[str, Any], interval: float) -> dict[str, Any]:
        self._ensure_compiled()
        from amici.sim.sundials import run_simulation

        # 1. Push upstream-driven state into the model.
        units = _species_units(self.config)
        current_states = dict(state.get("states") or {})
        current_params = dict(state.get("parameters") or {})
        current_fixed = dict(state.get("fixed_parameters") or {})

        # The store holds species in the configured `units`; AMICI integrates
        # from its native state (amount for substance-only species, concentration
        # otherwise), so translate back before seeding (issue #22).
        x0 = [
            _from_units(
                float(current_states.get(sid, 0.0)), sid, self._species_info, units
            )
            for sid in self._state_ids
        ]
        self._model.set_initial_state(x0)

        if current_params and self._free_param_names:
            defaults_free = list(self._model.get_free_parameters())
            p = [
                float(current_params.get(name, defaults_free[i]))
                for i, name in enumerate(self._free_param_names)
            ]
            self._model.set_free_parameters(p)
        if current_fixed and self._fixed_param_names:
            defaults_fixed = list(self._model.get_fixed_parameters())
            k = [
                float(current_fixed.get(name, defaults_fixed[i]))
                for i, name in enumerate(self._fixed_param_names)
            ]
            self._model.set_fixed_parameters(k)

        # 2. Integrate from t=0 to t=interval (relative time per step).
        self._model.set_t0(0.0)
        self._model.set_timepoints([float(interval)])
        rdata = run_simulation(self._model, self._solver)
        if int(rdata.status) != 0:
            raise RuntimeError(
                f"AMICI integration failed: status={int(rdata.status)} "
                f"after interval={interval} from x0={x0}"
            )

        # 3. Read terminal state + observables back. Report species in the
        # configured `units`; the delta is taken against the store value (also in
        # `units`) so the store lands on the correct absolute value (issue #22).
        x_final = rdata.x[-1] if rdata.x is not None else []
        new_states = {
            sid: _to_units(float(x_final[i]), sid, self._species_info, units)
            for i, sid in enumerate(self._state_ids)
        }
        state_deltas = {
            sid: new_states[sid] - float(current_states.get(sid, 0.0))
            for sid in self._state_ids
        }

        obs_deltas: dict[str, float] = {}
        if rdata.y is not None and self._obs_ids:
            y_final = rdata.y[-1]
            for i, oid in enumerate(self._obs_ids):
                current_y = float(y_final[i])
                obs_deltas[oid] = current_y - self._prev_obs.get(oid, 0.0)
                self._prev_obs[oid] = current_y

        return {"states": state_deltas, "observables": obs_deltas}


# --------------------------------------------------------------------------- #
# One-shot Steps                                                              #
# --------------------------------------------------------------------------- #


class AmiciUTCStep(UniformTimeCourseStep):
    """One-shot uniform time course via AMICI.

    Implements the shared ``engine_core.UniformTimeCourseStep`` contract (fixed
    ``model_source``/``time``/``n_points`` inputs and canonical
    ``{result: {time, columns, values}}`` output); only the AMICI integration is
    local. One column per AMICI state id (the species ids from the SBML).
    """

    config_schema = {**UniformTimeCourseStep.config_schema, **_SOLVER_CONFIG_SCHEMA}

    def _model_config(self, model_source: str) -> dict:
        # Inline-clear the other source keys so exactly one is set.
        cfg = dict(self.config)
        cfg.update(antimony="", sbml="", sbml_file=model_source)
        return cfg

    def simulate(self, model_source, time, n_points):
        from amici.sim.sundials import run_simulation

        cfg = self._model_config(model_source)
        _mod, model = _load_model(cfg)
        solver = model.create_solver()
        _configure_solver(solver, self.config)

        state_ids = list(model.get_state_ids())
        model.set_initial_state(list(model.get_initial_state()))
        timepoints = [time * i / (n_points - 1) for i in range(n_points)]
        model.set_t0(0.0)
        model.set_timepoints([float(t) for t in timepoints])

        rdata = run_simulation(model, solver)
        if int(rdata.status) != 0:
            raise RuntimeError(
                f"AMICI UTC integration failed: status={int(rdata.status)} "
                f"over horizon={time} with n_points={n_points}"
            )

        # Report every species in the configured units (issue #22): AMICI's raw
        # state is an amount for hasOnlySubstanceUnits species, a concentration
        # otherwise. Columns are exactly the state ids, so every column converts.
        units = _species_units(self.config)
        info = _species_unit_info(*_resolve_source(cfg))
        xs = rdata.x
        values = [
            [
                _to_units(xs[r][c], state_ids[c], info, units)
                for c in range(len(state_ids))
            ]
            for r in range(len(timepoints))
        ]
        return timepoints, state_ids, values


class AmiciSteadyStateStep(SteadyStateStep):
    """One-shot steady-state solve via AMICI.

    Implements the shared ``engine_core.SteadyStateStep`` contract: runtime input
    ``model_source``. Integrates to steady state using AMICI's ``t = inf``
    timepoint and emits the final value of each state id as
    ``{result: {kind: "steady_state", time: None, observables: {id: value}}}``.
    """

    config_schema = {**SteadyStateStep.config_schema, **_SOLVER_CONFIG_SCHEMA}

    def steady_state(self, model_source):
        from amici.sim.sundials import run_simulation

        cfg = dict(self.config)
        cfg.update(antimony="", sbml="", sbml_file=model_source)
        _mod, model = _load_model(cfg)
        solver = model.create_solver()
        _configure_solver(solver, self.config)

        state_ids = list(model.get_state_ids())
        model.set_initial_state(list(model.get_initial_state()))
        model.set_t0(0.0)
        model.set_timepoints([float("inf")])  # AMICI solves to steady state

        rdata = run_simulation(model, solver)
        if int(rdata.status) != 0:
            raise RuntimeError(
                f"AMICI steady-state solve failed: status={int(rdata.status)}"
            )

        # Report each species in the configured units (issue #22).
        units = _species_units(self.config)
        info = _species_unit_info(*_resolve_source(cfg))
        x_final = rdata.x[-1]
        return {
            sid: _to_units(x_final[i], sid, info, units)
            for i, sid in enumerate(state_ids)
        }


class AmiciFullReportUTCStep(UniformTimeCourseStep):
    """One-shot full-report uniform time course via AMICI.

    Unlike :class:`AmiciUTCStep` (state/species only), this one-shot Step emits
    the SED-ML report's full set — floating species (``rdata.x`` / state ids) AND
    reaction **fluxes** (``rdata.w`` for the model's ``flux_<Rid>`` expressions,
    renamed to the bare SBML reaction id) — conforming to the shared
    ``engine_core`` uniform-time-course contract (runtime ``model_source`` /
    ``time`` / ``n_points`` inputs → canonical ``{result: {time, columns,
    values}}``). This AMICI-specific capability (matching the BioSimulators AMICI
    reference, which reports fluxes too) previously lived as an adapter inside
    viva-biomodels and now belongs with the AMICI wrapper so any consumer can
    reuse it. Constant parameters/compartments are completed by the consumer
    downstream.
    """

    config_schema = {**UniformTimeCourseStep.config_schema, **_SOLVER_CONFIG_SCHEMA}

    def simulate(self, model_source, time, n_points):
        import numpy as np
        from amici.sim.sundials import run_simulation

        horizon = float(time)
        cfg = {"sbml_file": model_source, "antimony": "", "sbml": ""}
        _mod, model = _load_model(cfg)
        solver = model.create_solver()
        _configure_solver(solver, self.config)

        state_ids = list(model.get_state_ids())
        model.set_initial_state(list(model.get_initial_state()))
        timepoints = [horizon * i / (n_points - 1) for i in range(n_points)]
        model.set_t0(0.0)
        model.set_timepoints([float(t) for t in timepoints])

        rdata = run_simulation(model, solver)
        if int(rdata.status) != 0:
            raise RuntimeError(
                f"AMICI UTC integration failed: status={int(rdata.status)} "
                f"over horizon={horizon} with n_points={n_points}"
            )

        xs = rdata.x
        # Reaction fluxes live in the expression vector rdata.w as flux_<Rid>.
        expr_ids = (
            list(model.get_expression_ids())
            if hasattr(model, "get_expression_ids")
            else []
        )
        flux = [
            (i, eid[len("flux_"):])
            for i, eid in enumerate(expr_ids)
            if eid.startswith("flux_")
        ]
        w = getattr(rdata, "w", None)
        wnp = np.asarray(w) if w is not None else None

        # Species columns are reported in the configured units (issue #22);
        # reaction-flux columns are not species, so _to_units leaves them as-is.
        units = _species_units(self.config)
        info = _species_unit_info(*_resolve_source(cfg))
        columns = list(state_ids) + [rid for _, rid in flux]
        values = []
        for r in range(len(timepoints)):
            row = [
                _to_units(xs[r][c], state_ids[c], info, units)
                for c in range(len(state_ids))
            ]
            if wnp is not None:
                row += [wnp[r][i] for i, _ in flux]
            values.append(row)
        return list(timepoints), columns, values
