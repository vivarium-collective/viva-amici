"""species_units: one unit for every species, whatever its SBML flag (#22).

AMICI reports a species with ``hasOnlySubstanceUnits="true"`` as an AMOUNT and
every other species as a CONCENTRATION, so one result silently mixes the two.
These tests pin the ``species_units`` setting (``concentration`` default, or
``amount``) that hides that inconsistency — matching the viva-tellurium (#14)
and viva-copasi (#18) siblings.

The model is the issue's reproduction: two species in a compartment of size 2,
each with initial concentration 5; A is ordinary, B is substance-only. So
B's amount is 10 and its concentration is 5.
"""

from __future__ import annotations

import pytest

pytest.importorskip("amici")
pytest.importorskip("libsbml")

from process_bigraph import allocate_core  # noqa: E402

from viva_amici import (  # noqa: E402
    AmiciFullReportUTCStep,
    AmiciProcess,
    AmiciSteadyStateStep,
    AmiciUTCStep,
)

# Compartment size 2; A ordinary (conc 5), B hasOnlySubstanceUnits (amount 10,
# concentration 5). No reactions, so values are constant over time.
_UNITS_SBML = """<?xml version="1.0" encoding="UTF-8"?>
<sbml xmlns="http://www.sbml.org/sbml/level3/version2/core" level="3" version="2">
  <model id="m">
    <listOfCompartments>
      <compartment id="c" size="2" spatialDimensions="3" constant="true"/>
    </listOfCompartments>
    <listOfSpecies>
      <species id="A" compartment="c" initialConcentration="5"
               hasOnlySubstanceUnits="false" boundaryCondition="false" constant="false"/>
      <species id="B" compartment="c" initialConcentration="5"
               hasOnlySubstanceUnits="true" boundaryCondition="false" constant="false"/>
    </listOfSpecies>
  </model>
</sbml>"""


@pytest.fixture
def units_model(tmp_path) -> str:
    path = tmp_path / "units.sbml"
    path.write_text(_UNITS_SBML)
    return str(path)


def _row0(cols, values) -> dict[str, float]:
    return {c: float(v) for c, v in zip(cols, values[0])}


# --- config default ---------------------------------------------------------

def test_species_units_defaults_to_concentration():
    step = AmiciUTCStep(config={"model_id": "su_default"}, core=allocate_core())
    assert step.config["species_units"] == "concentration"


# --- full-report UTC (the issue's reproduction) -----------------------------

def test_full_report_default_reports_concentration(units_model):
    """Default: the substance-only species B is reported as a concentration (5),
    not AMICI's raw amount (10) — so it agrees with the siblings."""
    _, cols, values = AmiciFullReportUTCStep(core=allocate_core()).simulate(
        units_model, 1.0, 2
    )
    row = _row0(cols, values)
    assert row["A"] == pytest.approx(5.0)
    assert row["B"] == pytest.approx(5.0)


def test_full_report_amount_reports_amounts(units_model):
    """species_units='amount': every species is an amount — A scaled up by the
    compartment size (10), B already an amount (10)."""
    _, cols, values = AmiciFullReportUTCStep(
        config={"species_units": "amount"}, core=allocate_core()
    ).simulate(units_model, 1.0, 2)
    row = _row0(cols, values)
    assert row["A"] == pytest.approx(10.0)
    assert row["B"] == pytest.approx(10.0)


# --- plain UTC step ---------------------------------------------------------

def test_utc_amount_vs_concentration_relationship(units_model):
    """amount == concentration * compartment_size for every species."""
    _, cc, cv = AmiciUTCStep(
        config={"species_units": "concentration"}, core=allocate_core()
    ).simulate(units_model, 1.0, 2)
    _, ac, av = AmiciUTCStep(
        config={"species_units": "amount"}, core=allocate_core()
    ).simulate(units_model, 1.0, 2)
    conc, amt = _row0(cc, cv), _row0(ac, av)
    assert amt["A"] == pytest.approx(conc["A"] * 2.0)
    assert amt["B"] == pytest.approx(conc["B"] * 2.0)


# --- steady state -----------------------------------------------------------

def test_steady_state_species_units(units_model):
    core = allocate_core()
    conc = AmiciSteadyStateStep(core=core).steady_state(units_model)
    amount = AmiciSteadyStateStep(
        config={"species_units": "amount"}, core=core
    ).steady_state(units_model)
    assert float(conc["B"]) == pytest.approx(5.0)
    assert float(amount["B"]) == pytest.approx(10.0)


# --- validation -------------------------------------------------------------

def test_species_units_invalid_raises(units_model):
    with pytest.raises(ValueError, match="species_units='particles' is invalid"):
        AmiciUTCStep(
            config={"species_units": "particles"}, core=allocate_core()
        ).simulate(units_model, 1.0, 2)


# --- Process: initial_state + round-trip ------------------------------------

def test_process_initial_state_species_units():
    """AmiciProcess.initial_state reports the configured units for its states."""
    core = allocate_core()
    conc = AmiciProcess(
        config={"sbml": _UNITS_SBML, "model_id": "su_proc_conc"}, core=core
    ).initial_state()
    amount = AmiciProcess(
        config={"sbml": _UNITS_SBML, "model_id": "su_proc_amt",
                "species_units": "amount"},
        core=core,
    ).initial_state()
    assert conc["states"]["B"] == pytest.approx(5.0)
    assert amount["states"]["B"] == pytest.approx(10.0)


def test_process_round_trip_is_unit_consistent():
    """A store held in `units` feeds back through update() without drift: with no
    reactions the state is constant, so every delta is ~0 whatever the units."""
    core = allocate_core()
    for units, b in (("concentration", 5.0), ("amount", 10.0)):
        proc = AmiciProcess(
            config={"sbml": _UNITS_SBML, "model_id": f"su_proc_rt_{units}",
                    "species_units": units},
            core=core,
        )
        init = proc.initial_state()["states"]
        assert init["B"] == pytest.approx(b)
        out = proc.update(
            {"states": init, "parameters": {}, "fixed_parameters": {}},
            interval=1.0,
        )
        # No dynamics -> the end-of-interval value equals the start -> delta ~0.
        assert out["states"]["A"] == pytest.approx(0.0, abs=1e-6)
        assert out["states"]["B"] == pytest.approx(0.0, abs=1e-6)
