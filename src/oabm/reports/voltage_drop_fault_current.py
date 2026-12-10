"""Model-derived voltage drop and available fault current summary report (Part of #233).

Computes per-run NEC voltage drop (1-phase and 3-phase, copper and aluminum) and
point-to-point available fault current (symmetrical RMS amps) down a radial
service/feeder tree so permit submittals verify 3%/5% VD thresholds and equipment
AIC ratings. Quantity- and engineering-only; never embeds pricing.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import sqrt

__all__ = [
    "ConductorRunSpec",
    "VoltageDropResult",
    "TransformerSpec",
    "FaultCurrentNode",
    "FaultCurrentResult",
    "VoltageDropFaultSummary",
    "compute_voltage_drop",
    "compute_fault_current_tree",
    "build_voltage_drop_fault_summary",
]

# Approximate DC/AC resistance in ohms per 1,000 ft at 75C (NEC Ch. 9 Table 8/9)
_OHMS_PER_KFT_CU: dict[str, float] = {
    "14 AWG": 3.14,
    "12 AWG": 1.98,
    "10 AWG": 1.24,
    "8 AWG": 0.778,
    "6 AWG": 0.491,
    "4 AWG": 0.308,
    "3 AWG": 0.245,
    "2 AWG": 0.194,
    "1 AWG": 0.154,
    "1/0 AWG": 0.122,
    "2/0 AWG": 0.0967,
    "3/0 AWG": 0.0766,
    "4/0 AWG": 0.0608,
    "250 kcmil": 0.0515,
    "350 kcmil": 0.0367,
    "500 kcmil": 0.0258,
}

# Standard Bussmann C-values for copper conductors in steel/PVC conduit (approximate 60Hz)
_C_VALUE_CU_PVC: dict[str, float] = {
    "14 AWG": 389.0,
    "12 AWG": 617.0,
    "10 AWG": 981.0,
    "8 AWG": 1557.0,
    "6 AWG": 2478.0,
    "4 AWG": 3915.0,
    "3 AWG": 4911.0,
    "2 AWG": 6120.0,
    "1 AWG": 7639.0,
    "1/0 AWG": 9473.0,
    "2/0 AWG": 11703.0,
    "3/0 AWG": 14453.0,
    "4/0 AWG": 17482.0,
    "250 kcmil": 19936.0,
    "350 kcmil": 24987.0,
    "500 kcmil": 30096.0,
}

_AL_RESISTANCE_FACTOR = 1.64


@dataclass(frozen=True)
class ConductorRunSpec:
    """Single feeder or branch-circuit run for voltage-drop analysis."""

    run_id: str
    kind: str  # "feeder" or "branch"
    voltage_v: float
    phase_count: int  # 1 or 3
    load_amps: float
    length_ft: float
    conductor_size: str
    material: str = "copper"
    parallel_sets: int = 1
    upstream_vd_pct: float = 0.0


@dataclass(frozen=True)
class VoltageDropResult:
    """Voltage drop result for one conductor run."""

    run_id: str
    kind: str
    voltage_drop_v: float
    voltage_drop_pct: float
    combined_vd_pct: float
    exceeds_run_limit: bool
    exceeds_combined_limit: bool


@dataclass(frozen=True)
class TransformerSpec:
    """Utility or building transformer source for fault-current analysis."""

    kva: float
    secondary_voltage_v: float
    phase_count: int  # 1 or 3
    impedance_pct: float  # e.g., 2.5 for 2.5% Z


@dataclass(frozen=True)
class FaultCurrentNode:
    """Equipment node along a radial feeder chain."""

    node_id: str
    parent_id: str | None  # None means fed directly from transformer
    conductor_size: str
    length_ft: float
    parallel_sets: int = 1
    equipment_aic_rating_amps: float = 10000.0
    material: str = "copper"


@dataclass(frozen=True)
class FaultCurrentResult:
    """Available symmetrical RMS fault current at one equipment node."""

    node_id: str
    available_fault_amps: float
    equipment_aic_rating_amps: float
    aic_adequate: bool


@dataclass(frozen=True)
class VoltageDropFaultSummary:
    """Combined permit-ready voltage drop and fault current summary."""

    voltage_drop_results: tuple[VoltageDropResult, ...]
    fault_current_results: tuple[FaultCurrentResult, ...]
    vd_violation_count: int
    aic_violation_count: int
    markdown: str


def compute_voltage_drop(spec: ConductorRunSpec) -> VoltageDropResult:
    """Compute NEC voltage drop and 3% / 5% threshold compliance for one run."""
    if spec.voltage_v <= 0 or spec.length_ft < 0 or spec.load_amps < 0 or spec.parallel_sets <= 0:
        raise ValueError(f"Invalid parameters for run {spec.run_id!r}")
    if spec.phase_count not in (1, 3):
        raise ValueError("phase_count must be 1 or 3")

    r_cu = _OHMS_PER_KFT_CU.get(spec.conductor_size)
    if r_cu is None:
        raise ValueError(f"Unsupported conductor size: {spec.conductor_size!r}")
    r_per_kft = r_cu if spec.material.lower() == "copper" else r_cu * _AL_RESISTANCE_FACTOR

    phase_mult = 2.0 if spec.phase_count == 1 else sqrt(3.0)
    vd_v = (phase_mult * spec.length_ft * spec.load_amps * r_per_kft) / (1000.0 * spec.parallel_sets)
    vd_pct = (vd_v / spec.voltage_v) * 100.0
    combined_pct = vd_pct + max(0.0, spec.upstream_vd_pct)

    return VoltageDropResult(
        run_id=spec.run_id,
        kind=spec.kind,
        voltage_drop_v=round(vd_v, 2),
        voltage_drop_pct=round(vd_pct, 2),
        combined_vd_pct=round(combined_pct, 2),
        exceeds_run_limit=vd_pct > 3.0,
        exceeds_combined_limit=combined_pct > 5.0,
    )


def compute_fault_current_tree(
    transformer: TransformerSpec,
    nodes: tuple[FaultCurrentNode, ...] | list[FaultCurrentNode],
) -> tuple[FaultCurrentResult, ...]:
    """Compute point-to-point symmetrical available fault current down a radial tree."""
    if transformer.kva <= 0 or transformer.secondary_voltage_v <= 0 or transformer.impedance_pct <= 0:
        raise ValueError("Transformer kva, secondary_voltage_v, and impedance_pct must be positive")
    if transformer.phase_count not in (1, 3):
        raise ValueError("Transformer phase_count must be 1 or 3")

    if transformer.phase_count == 3:
        i_fla = (transformer.kva * 1000.0) / (sqrt(3.0) * transformer.secondary_voltage_v)
    else:
        i_fla = (transformer.kva * 1000.0) / transformer.secondary_voltage_v
    i_sca_tx = i_fla / (transformer.impedance_pct / 100.0)

    sca_by_node: dict[str, float] = {}
    results: list[FaultCurrentResult] = []

    for node in nodes:
        upstream_sca = i_sca_tx if node.parent_id is None else sca_by_node[node.parent_id]
        c_val = _C_VALUE_CU_PVC.get(node.conductor_size)
        if c_val is None:
            raise ValueError(f"Unsupported conductor size: {node.conductor_size!r}")
        if node.material.lower() != "copper":
            c_val = c_val / _AL_RESISTANCE_FACTOR

        if node.length_ft <= 0:
            node_sca = upstream_sca
        else:
            factor = sqrt(3.0) if transformer.phase_count == 3 else 2.0
            f_val = (factor * node.length_ft * upstream_sca) / (
                c_val * max(1, node.parallel_sets) * transformer.secondary_voltage_v
            )
            m_mult = 1.0 / (1.0 + f_val)
            node_sca = upstream_sca * m_mult

        sca_by_node[node.node_id] = node_sca
        rounded_sca = round(node_sca, 1)
        results.append(
            FaultCurrentResult(
                node_id=node.node_id,
                available_fault_amps=rounded_sca,
                equipment_aic_rating_amps=node.equipment_aic_rating_amps,
                aic_adequate=rounded_sca <= node.equipment_aic_rating_amps,
            )
        )

    return tuple(results)


def build_voltage_drop_fault_summary(
    runs: tuple[ConductorRunSpec, ...] | list[ConductorRunSpec],
    transformer: TransformerSpec,
    nodes: tuple[FaultCurrentNode, ...] | list[FaultCurrentNode],
) -> VoltageDropFaultSummary:
    """Build combined voltage-drop and fault-current permit summary with Markdown output."""
    vd_results = tuple(compute_voltage_drop(r) for r in runs)
    fc_results = compute_fault_current_tree(transformer, nodes)

    vd_violations = sum(1 for r in vd_results if r.exceeds_run_limit or r.exceeds_combined_limit)
    aic_violations = sum(1 for r in fc_results if not r.aic_adequate)

    lines = [
        "# Voltage Drop and Fault Current Summary",
        "",
        "## Voltage Drop",
        "| Run | Kind | VD (V) | VD (%) | Combined (%) | Status |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    for r in vd_results:
        status = "FLAG" if (r.exceeds_run_limit or r.exceeds_combined_limit) else "OK"
        lines.append(
            f"| {r.run_id} | {r.kind} | {r.voltage_drop_v:.2f} | {r.voltage_drop_pct:.2f}% | "
            f"{r.combined_vd_pct:.2f}% | {status} |"
        )

    lines.extend(
        [
            "",
            "## Available Fault Current (AIC)",
            "| Equipment | Available Fault (A) | AIC Rating (A) | Status |",
            "| --- | ---: | ---: | --- |",
        ]
    )
    for r in fc_results:
        status = "OK" if r.aic_adequate else "EXCEEDS AIC"
        lines.append(
            f"| {r.node_id} | {r.available_fault_amps:,.1f} | {r.equipment_aic_rating_amps:,.0f} | {status} |"
        )

    return VoltageDropFaultSummary(
        voltage_drop_results=vd_results,
        fault_current_results=fc_results,
        vd_violation_count=vd_violations,
        aic_violation_count=aic_violations,
        markdown="\n".join(lines),
    )
