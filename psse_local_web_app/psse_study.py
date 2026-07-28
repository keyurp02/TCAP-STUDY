# -*- coding: utf-8 -*-
"""
COMBINED PSS/E DATA-CENTER LOAD ADDITION + N-1 CONTINGENCY WORKFLOW

For every POI in the JSON configuration, this script:
  1. Reloads the original SAV case.
  2. Adds the POI data-center bus, jumper, and load.
  3. Redispatches selected remote generators while enforcing PMIN/PMAX.
  4. Saves the modified and solved POI-specific SAV case.
  5. Runs radius-based DFAX/ACCC and a direct N-1 sweep on that modified SAV.
  6. Writes SAV, JSON, SUB, CON, MON, DFX, ACC, and CSV outputs.

The POIs remain independent: the original case is reloaded before each POI.
"""

from __future__ import annotations

import re
import csv
import html
import traceback
import time

import argparse
import json
import math
import os
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set


# =============================================================================
# DATA CLASSES
# =============================================================================

@dataclass(frozen=True)
class MachineKey:
    bus: int
    machine_id: str


@dataclass
class MachineState:
    key: MachineKey
    p: float
    pmin: float
    pmax: float
    distance: int


@dataclass
class PoiLoad:
    poi_bus: int
    new_bus: int
    load_id: str
    mw: float
    power_factor: float
    mvar: float


# =============================================================================
# BASIC HELPERS
# =============================================================================

def check_ierr(ierr, action: str) -> None:
    """
    Validate a PSS/E API return value.

    Some PSS/E 35.6 APIs return:
        ierr
    while others return:
        (ierr, additional_output)

    Only the first tuple element is the actual error code.
    """
    raw_result = ierr

    if isinstance(ierr, tuple):
        if not ierr:
            ierr_code = 0
        else:
            ierr_code = int(ierr[0])
    else:
        ierr_code = int(ierr)

    if ierr_code != 0:
        raise RuntimeError(
            "PSS/E API error {} while executing: {}. Full return: {!r}"
            .format(ierr_code, action, raw_result)
        )


def normalize_id(value: str) -> str:
    return str(value).strip()[:2].ljust(2)


def flatten_single_field(value):
    if value is None:
        return []

    if isinstance(value, tuple):
        value = list(value)

    if len(value) == 1 and isinstance(value[0], (list, tuple)):
        return list(value[0])

    return list(value)


def calculate_mvar(mw: float, power_factor: float) -> float:
    if mw < 0.0:
        raise ValueError("Load MW must be non-negative.")

    if not 0.0 < power_factor <= 1.0:
        raise ValueError(
            "Power factor must be greater than 0 and less than or equal to 1."
        )

    return mw * math.tan(math.acos(power_factor))


def derive_six_digit_bus_number(poi_bus: int) -> int:
    """
    Example:
        POI 2454 -> 245400

    For small IEEE bus numbers, specify new_bus explicitly in the JSON:
        POI 2 -> new_bus 200000
    """
    if poi_bus <= 0 or poi_bus > 9999:
        raise ValueError(
            "Cannot derive a six-digit bus from POI {}. "
            "Specify new_bus explicitly.".format(poi_bus)
        )

    new_bus = poi_bus * 100

    if not 100000 <= new_bus <= 999999:
        raise ValueError(
            "Derived bus {} is not six digits. "
            "Specify new_bus explicitly.".format(new_bus)
        )

    return new_bus


# =============================================================================
# PSS/E INITIALIZATION
# =============================================================================

def initialize_psse(psse_bin: Optional[str], max_buses: int = 150000):
    """
    Initialize PSS/E from a normal IDE.

    This version trusts the configured PSSPY folder directly instead of
    requiring a particular psspy filename.
    """
    if not psse_bin:
        raise RuntimeError(
            "Set 'psse_bin' in config_example.json, for example:\n"
            "C:/Program Files/PTI/PSSE35/35.6/PSSPY39"
        )

    selected_psspy_path = os.path.abspath(
        os.path.expanduser(psse_bin)
    )

    if not os.path.isdir(selected_psspy_path):
        raise RuntimeError(
            "Configured PSS/E Python folder does not exist:\n{}"
            .format(selected_psspy_path)
        )

    # Add the PSSPY folder to Python module search path.
    if selected_psspy_path not in sys.path:
        sys.path.insert(0, selected_psspy_path)

    version_root = os.path.dirname(selected_psspy_path)

    # Add likely DLL folders.
    dll_candidates = [
        selected_psspy_path,
        version_root,
        os.path.join(version_root, "PSSBIN"),
    ]

    for dll_path in dll_candidates:
        if not os.path.isdir(dll_path):
            continue

        os.environ["PATH"] = (
            dll_path
            + os.pathsep
            + os.environ.get("PATH", "")
        )

        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(dll_path)
            except OSError:
                pass

    print(
        "Using configured PSS/E Python folder: {}"
        .format(selected_psspy_path)
    )

    # Import the PSS/E release bootstrap module first when available.
    try:
        import psse35  # noqa: F401
    except ImportError:
        pass

    try:
        import psspy
        import redirect
    except ImportError as exc:
        raise RuntimeError(
            "The configured folder exists, but psspy could not be imported.\n"
            "Configured folder: {}\n"
            "Python executable: {}\n"
            "Python version: {}.{}\n"
            "PSSPY39 requires 64-bit Python 3.9."
            .format(
                selected_psspy_path,
                sys.executable,
                sys.version_info.major,
                sys.version_info.minor,
            )
        ) from exc

    try:
        redirect.psse2py()
    except Exception as exc:
        if exc.__class__.__name__ == "RedirectError":
            print(
                "PSS/E output redirection is already active; continuing."
            )
        else:
            raise

    ierr = psspy.psseinit(max_buses)
    check_ierr(ierr, "psseinit")

    return psspy


# =============================================================================
# POWER FLOW
# =============================================================================

def enable_var_limits(options, option_count=8):
    """
    Return validated PSS/E solution options with VAR limits set to
    "Apply automatically".

    For FNSL and FDNS, OPTIONS(7) is the VAR-limit control:
      -1 = Ignore
       0 = Apply immediately
      >0 = Apply at iteration n
      99 = Apply automatically / use PSS/E automatic timing

    Python lists are zero-based, so OPTIONS(7) is options[6].
    """
    normalized = list(options)

    if len(normalized) != option_count:
        raise ValueError(
            "PSS/E solution options must contain exactly {} integers; got {}."
            .format(option_count, len(normalized))
        )

    normalized = [int(value) for value in normalized]
    normalized[6] = 99
    return normalized


def solve_fnsl(
    psspy,
    mismatch_warning_threshold: float = 0.1,
) -> None:
    """
    FNSL settings:
      - transformer tap adjustment disabled
      - area interchange control disabled
      - phase shifter adjustment disabled
      - DC tap adjustment disabled
      - switched shunts enabled
      - no flat start
      - reactive limits enabled
      - standard Newton solution
    """
    options = enable_var_limits([
        0,
        0,
        0,
        0,
        1,
        0,
        1,
        0,
    ])

    ierr = psspy.fnsl(options)
    check_ierr(ierr, "FNSL")

    solved_code = psspy.solved()

    if solved_code != 0:
        raise RuntimeError(
            "Power flow did not converge. psspy.solved() returned {}."
            .format(solved_code)
        )

    # SYSMSM return format differs by PSS/E version.
    result = psspy.sysmsm()

    if isinstance(result, tuple):
        if len(result) >= 2:
            ierr = result[0]
            mismatch = float(result[1])

            if ierr == 0 and abs(mismatch) > mismatch_warning_threshold:
                print(
                    "WARNING: System mismatch is {:.4f} MVA."
                    .format(mismatch)
                )
    else:
        mismatch = float(result)

        if abs(mismatch) > mismatch_warning_threshold:
            print(
                "WARNING: System mismatch is {:.4f} MVA."
                .format(mismatch)
            )


# =============================================================================
# BUS AND SWING INFORMATION
# =============================================================================

def bus_exists(psspy, bus_number: int) -> bool:
    ierr, _ = psspy.busint(bus_number, "TYPE")
    return ierr == 0


def get_bus_int(psspy, bus_number: int, field: str) -> int:
    ierr, value = psspy.busint(bus_number, field)
    check_ierr(ierr, "read {} at bus {}".format(field, bus_number))
    return int(value)


def get_bus_base_kv(psspy, bus_number: int) -> float:
    ierr, value = psspy.busdat(bus_number, "BASE")
    check_ierr(ierr, "read base kV at bus {}".format(bus_number))
    return float(value)


def find_swing_buses(psspy) -> List[int]:
    ierr, arrays = psspy.abusint(
        -1,
        2,
        ["NUMBER", "TYPE"],
    )
    check_ierr(ierr, "query in-service buses")

    numbers = flatten_single_field([arrays[0]])
    types = flatten_single_field([arrays[1]])

    swing_buses = [
        int(bus)
        for bus, bus_type in zip(numbers, types)
        if int(bus_type) == 3
    ]

    if not swing_buses:
        raise RuntimeError("No in-service swing bus was found.")

    return swing_buses


# =============================================================================
# MACHINE HELPERS
# =============================================================================

def read_machine_status(psspy, key: MachineKey) -> int:
    ierr, value = psspy.macint(
        key.bus,
        key.machine_id,
        "STATUS",
    )
    check_ierr(
        ierr,
        "read status for machine {}/{}".format(
            key.bus,
            key.machine_id.strip(),
        ),
    )
    return int(value)


def read_machine_real(psspy, key: MachineKey, field: str) -> float:
    ierr, value = psspy.macdat(
        key.bus,
        key.machine_id,
        field,
    )
    check_ierr(
        ierr,
        "read {} for machine {}/{}".format(
            field,
            key.bus,
            key.machine_id.strip(),
        ),
    )
    return float(value)


def set_machine_p(psspy, key: MachineKey, p_mw: float) -> None:
    _i = psspy.getdefaultint()
    _f = psspy.getdefaultreal()

    intgar = [_i] * 6
    realar = [_f] * 17

    realar[0] = float(p_mw)

    ierr = psspy.machine_chng_2(
        key.bus,
        key.machine_id,
        intgar,
        realar,
    )
    check_ierr(
        ierr,
        "set machine {}/{} to {:.4f} MW".format(
            key.bus,
            key.machine_id.strip(),
            p_mw,
        ),
    )


def get_bus_generation_mw(psspy, bus_number: int) -> float:
    """
    Sum active power from all in-service machines at the specified bus.
    """
    total_p_mw = 0.0

    ierr = psspy.inimac(bus_number)
    check_ierr(
        ierr,
        "initialize machine iterator at bus {}".format(bus_number),
    )

    while True:
        result = psspy.nxtmac(bus_number)

        if not isinstance(result, tuple) or len(result) < 2:
            raise RuntimeError(
                "Unexpected NXTMAC return format at bus {}: {!r}"
                .format(bus_number, result)
            )

        ierr = result[0]
        machine_id = result[1]

        if ierr != 0:
            break

        key = MachineKey(
            bus=bus_number,
            machine_id=normalize_id(machine_id),
        )

        if read_machine_status(psspy, key) != 1:
            continue

        total_p_mw += read_machine_real(psspy, key, "P")

    return total_p_mw


def get_total_swing_generation(
    psspy,
    swing_buses: Sequence[int],
) -> float:
    return sum(
        get_bus_generation_mw(psspy, bus)
        for bus in swing_buses
    )


# =============================================================================
# NETWORK GRAPH AND DISTANCE
# =============================================================================

def build_in_service_adjacency(psspy) -> Dict[int, Set[int]]:
    """
    Build a complete in-service network graph.

    The graph includes:
      1. Non-transformer AC branches.
      2. Two-winding transformers.

    Including transformers is essential because many generator buses connect
    to the transmission system through generator step-up transformers.
    """
    graph: Dict[int, Set[int]] = {}

    def add_edges(from_buses, to_buses, statuses) -> None:
        for from_bus, to_bus, status in zip(
            from_buses,
            to_buses,
            statuses,
        ):
            if int(status) != 1:
                continue

            i = int(from_bus)
            j = int(to_bus)

            graph.setdefault(i, set()).add(j)
            graph.setdefault(j, set()).add(i)

    # ------------------------------------------------------------------
    # Non-transformer AC branches
    # ------------------------------------------------------------------
    ierr, arrays = psspy.abrnint(
        -1,
        1,
        3,
        1,
        1,
        ["FROMNUMBER", "TONUMBER", "STATUS"],
    )
    check_ierr(ierr, "query AC branches")

    add_edges(
        flatten_single_field([arrays[0]]),
        flatten_single_field([arrays[1]]),
        flatten_single_field([arrays[2]]),
    )

    # ------------------------------------------------------------------
    # Two-winding transformers
    # ------------------------------------------------------------------
    try:
        ierr, arrays = psspy.atrnint(
            -1,
            1,
            3,
            1,
            1,
            ["FROMNUMBER", "TONUMBER", "STATUS"],
        )

        if ierr == 0:
            add_edges(
                flatten_single_field([arrays[0]]),
                flatten_single_field([arrays[1]]),
                flatten_single_field([arrays[2]]),
            )
        else:
            print(
                "WARNING: ATRNINT returned ierr={}; "
                "transformer connections may be missing from the distance graph."
                .format(ierr)
            )

    except (AttributeError, TypeError) as exc:
        print(
            "WARNING: Could not query two-winding transformers using ATRNINT: {}"
            .format(exc)
        )

    return graph


def shortest_hop_distances(
    graph: Dict[int, Set[int]],
    sources: Sequence[int],
) -> Dict[int, int]:
    """
    Calculate distance from the nearest POI to every reachable bus.
    """
    distances: Dict[int, int] = {}
    queue = deque()

    for source in sources:
        source = int(source)
        distances[source] = 0
        queue.append(source)

    while queue:
        current_bus = queue.popleft()
        current_distance = distances[current_bus]

        for neighbor in graph.get(current_bus, set()):
            if neighbor not in distances:
                distances[neighbor] = current_distance + 1
                queue.append(neighbor)

    return distances


# =============================================================================
# NEW BUS, JUMPER, AND LOAD
# =============================================================================

def add_data_center_bus_and_jumper(
    psspy,
    poi_bus: int,
    new_bus: int,
    jumper_id: str,
    jumper_x_pu: float,
) -> None:
    if not bus_exists(psspy, poi_bus):
        raise ValueError("POI bus {} does not exist.".format(poi_bus))

    if bus_exists(psspy, new_bus):
        raise ValueError("New bus {} already exists.".format(new_bus))

    if not 100000 <= new_bus <= 999999:
        raise ValueError(
            "New bus {} must be a six-digit number.".format(new_bus)
        )

    base_kv = get_bus_base_kv(psspy, poi_bus)
    area = get_bus_int(psspy, poi_bus, "AREA")
    zone = get_bus_int(psspy, poi_bus, "ZONE")
    owner = get_bus_int(psspy, poi_bus, "OWNER")

    ierr = psspy.bus_data_4(
        new_bus,
        0,
        [1, area, zone, owner],
        [
            base_kv,
            1.0,
            0.0,
            1.1,
            0.9,
            1.1,
            0.9,
        ],
        "DC_{}".format(poi_bus)[:12],
    )
    check_ierr(
        ierr,
        "create data-center bus {}".format(new_bus),
    )

    intgar = [
        1,
        poi_bus,
        owner,
        0,
        0,
        0,
    ]

    realar = [
        0.0,
        max(float(jumper_x_pu), 1.0e-5),
        0.0,
        9999.0,
        9999.0,
        9999.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
    ]

    branch_errors = []

    try:
        ierr = psspy.branch_data_3(
            poi_bus,
            new_bus,
            jumper_id,
            intgar,
            realar,
        )

        if ierr == 0:
            return

        branch_errors.append(
            "branch_data_3 ierr={}".format(ierr)
        )

    except (TypeError, AttributeError) as exc:
        branch_errors.append(
            "branch_data_3: {}".format(exc)
        )

    try:
        ierr = psspy.branch_data(
            poi_bus,
            new_bus,
            jumper_id,
            intgar,
            realar,
        )

        if ierr == 0:
            return

        branch_errors.append(
            "branch_data ierr={}".format(ierr)
        )

    except (TypeError, AttributeError) as exc:
        branch_errors.append(
            "branch_data: {}".format(exc)
        )

    raise RuntimeError(
        "Unable to create jumper {}-{}. Attempts: {}"
        .format(
            poi_bus,
            new_bus,
            "; ".join(branch_errors),
        )
    )


def add_load(
    psspy,
    bus_number: int,
    load_id: str,
    mw: float,
    mvar: float,
) -> None:
    intgar = [
        1,
        1,
        1,
        1,
        0,
        0,
        0,
    ]

    realar = [
        mw,
        mvar,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
        0.0,
    ]

    ierr = psspy.load_data_6(
        bus_number,
        load_id,
        intgar,
        realar,
        "",
    )
    check_ierr(
        ierr,
        "add load {}/{}: {:.4f} MW, {:.4f} Mvar".format(
            bus_number,
            load_id.strip(),
            mw,
            mvar,
        ),
    )


# =============================================================================
# GENERATOR DISCOVERY: STRICTLY MORE THAN 10 HOPS
# =============================================================================

def discover_scaling_generators(
    psspy,
    distances: Dict[int, int],
    swing_buses: Set[int],
    maximum_generator_count: int = 3,
    minimum_generator_count: int = 2,
) -> List[MachineState]:
    """
    Select the farthest available in-service non-swing generators.

    Selection policy:
      - Exclude out-of-service machines.
      - Exclude all machines located at swing buses.
      - Keep only generators reachable from at least one POI.
      - Sort by distance from the nearest POI, farthest first.
      - Select up to 3 generators.
      - Require at least 2 generators.

    PMIN and PMAX are enforced later during redispatch.
    """
    ierr, int_arrays = psspy.amachint(
        -1,
        4,
        ["NUMBER", "STATUS"],
    )
    check_ierr(ierr, "query machine buses and statuses")

    ierr, char_arrays = psspy.amachchar(
        -1,
        4,
        ["ID"],
    )
    check_ierr(ierr, "query machine IDs")

    machine_buses = flatten_single_field([int_arrays[0]])
    statuses = flatten_single_field([int_arrays[1]])
    machine_ids = flatten_single_field([char_arrays[0]])

    candidates: List[MachineState] = []

    for bus, status, machine_id in zip(
        machine_buses,
        statuses,
        machine_ids,
    ):
        bus = int(bus)
        status = int(status)

        if status != 1:
            continue

        if bus in swing_buses:
            continue

        distance = distances.get(bus)

        if distance is None:
            continue

        key = MachineKey(
            bus=bus,
            machine_id=normalize_id(machine_id),
        )

        p = read_machine_real(psspy, key, "P")
        pmin = read_machine_real(psspy, key, "PMIN")
        pmax = read_machine_real(psspy, key, "PMAX")

        if pmax < pmin:
            print(
                "WARNING: Skipping machine {}/{} because "
                "PMAX {:.4f} is below PMIN {:.4f}."
                .format(
                    bus,
                    key.machine_id.strip(),
                    pmax,
                    pmin,
                )
            )
            continue

        candidates.append(
            MachineState(
                key=key,
                p=p,
                pmin=pmin,
                pmax=pmax,
                distance=distance,
            )
        )

    # Farthest generators first.
    candidates.sort(
        key=lambda machine: (
            -machine.distance,
            machine.key.bus,
            machine.key.machine_id,
        )
    )

    selected = candidates[:maximum_generator_count]

    if len(selected) < minimum_generator_count:
        raise RuntimeError(
            "Only {} reachable in-service non-swing generator(s) were found. "
            "At least {} are required. Check whether transformer connections "
            "are included in the network graph."
            .format(
                len(selected),
                minimum_generator_count,
            )
        )

    return selected


# =============================================================================
# REDISPATCH
# =============================================================================

def upward_headroom(machine: MachineState) -> float:
    return max(0.0, machine.pmax - machine.p)


def downward_footroom(machine: MachineState) -> float:
    return max(0.0, machine.p - machine.pmin)


def proportional_dispatch(
    required_mw: float,
    machines: Sequence[MachineState],
    direction: str,
) -> Dict[MachineKey, float]:
    if required_mw <= 0.0:
        return {}

    if direction == "up":
        capacities = {
            machine.key: upward_headroom(machine)
            for machine in machines
        }
        sign = 1.0

    elif direction == "down":
        capacities = {
            machine.key: downward_footroom(machine)
            for machine in machines
        }
        sign = -1.0

    else:
        raise ValueError("direction must be 'up' or 'down'")

    capacities = {
        key: capacity
        for key, capacity in capacities.items()
        if capacity > 1.0e-8
    }

    total_capacity = sum(capacities.values())

    if total_capacity <= 0.0:
        return {}

    amount = min(required_mw, total_capacity)

    changes = {
        key: sign * amount * capacity / total_capacity
        for key, capacity in capacities.items()
    }

    last_key = next(reversed(changes))
    residue = sign * amount - sum(changes.values())
    changes[last_key] += residue

    return changes


def apply_dispatch_changes(
    psspy,
    machines_by_key: Dict[MachineKey, MachineState],
    changes: Dict[MachineKey, float],
) -> None:
    for key, delta in changes.items():
        machine = machines_by_key[key]

        requested_p = machine.p + delta
        new_p = min(
            machine.pmax,
            max(machine.pmin, requested_p),
        )

        set_machine_p(psspy, key, new_p)
        machine.p = new_p


def redispatch_to_restore_swing(
    psspy,
    machines: List[MachineState],
    swing_buses: Sequence[int],
    base_swing_mw: float,
    tolerance_mw: float,
    max_iterations: int,
) -> List[dict]:
    machines_by_key = {
        machine.key: machine
        for machine in machines
    }

    redispatch_log: List[dict] = []

    for iteration in range(1, max_iterations + 1):
        current_swing_mw = get_total_swing_generation(
            psspy,
            swing_buses,
        )

        deviation_mw = current_swing_mw - base_swing_mw

        print(
            "Redispatch iteration {}: "
            "swing={:.4f} MW, "
            "base={:.4f} MW, "
            "deviation={:.4f} MW"
            .format(
                iteration,
                current_swing_mw,
                base_swing_mw,
                deviation_mw,
            )
        )

        if abs(deviation_mw) <= tolerance_mw:
            return redispatch_log

        if deviation_mw > 0.0:
            direction = "up"
            required_mw = deviation_mw
        else:
            direction = "down"
            required_mw = abs(deviation_mw)

        changes = proportional_dispatch(
            required_mw=required_mw,
            machines=machines,
            direction=direction,
        )

        if not changes:
            break

        apply_dispatch_changes(
            psspy=psspy,
            machines_by_key=machines_by_key,
            changes=changes,
        )

        solve_fnsl(psspy)

        redispatch_log.append(
            {
                "iteration": iteration,
                "direction": direction,
                "changes_mw": {
                    "{}/{}".format(
                        key.bus,
                        key.machine_id.strip(),
                    ): delta
                    for key, delta in changes.items()
                },
            }
        )

    final_swing_mw = get_total_swing_generation(
        psspy,
        swing_buses,
    )

    residual_mw = final_swing_mw - base_swing_mw

    remaining_up = sum(
        upward_headroom(machine)
        for machine in machines
    )

    remaining_down = sum(
        downward_footroom(machine)
        for machine in machines
    )

    raise RuntimeError(
        "Scaling generators could not restore swing generation "
        "without violating PMIN/PMAX limits. "
        "Residual deviation: {:.4f} MW. "
        "Remaining upward capability: {:.4f} MW. "
        "Remaining downward capability: {:.4f} MW."
        .format(
            residual_mw,
            remaining_up,
            remaining_down,
        )
    )


# =============================================================================
# CONFIGURATION
# =============================================================================

def prepare_pois(config: dict) -> List[PoiLoad]:
    raw_pois = config.get("pois", [])

    if not raw_pois:
        raise ValueError(
            "The configuration must contain at least one POI."
        )

    defaults = config.get("data_center", {})

    if "mw" not in defaults:
        raise ValueError(
            "data_center must contain mw."
        )

    if "power_factor" not in defaults:
        raise ValueError(
            "data_center must contain power_factor."
        )

    poi_loads: List[PoiLoad] = []
    used_new_buses: Set[int] = set()

    for index, item in enumerate(raw_pois, start=1):
        poi_bus = int(item["bus"])

        if "new_bus" in item:
            new_bus = int(item["new_bus"])
        else:
            new_bus = derive_six_digit_bus_number(poi_bus)

        if new_bus in used_new_buses:
            raise ValueError(
                "Duplicate new bus number {}.".format(new_bus)
            )

        used_new_buses.add(new_bus)

        mw = float(
            item.get(
                "mw",
                defaults["mw"],
            )
        )

        power_factor = float(
            item.get(
                "power_factor",
                defaults["power_factor"],
            )
        )

        mvar = calculate_mvar(
            mw,
            power_factor,
        )

        poi_loads.append(
            PoiLoad(
                poi_bus=poi_bus,
                new_bus=new_bus,
                load_id=normalize_id(
                    item.get("load_id", str(index))
                ),
                mw=mw,
                power_factor=power_factor,
                mvar=mvar,
            )
        )

    return poi_loads


def prompt_int(prompt: str, minimum: int = 1) -> int:
    """Prompt until the user enters an integer at or above minimum."""
    while True:
        value = input(prompt).strip()
        try:
            number = int(value)
        except ValueError:
            print("Enter a valid integer.")
            continue

        if number < minimum:
            print("Enter a value greater than or equal to {}.".format(minimum))
            continue

        return number


def prompt_positive_float(prompt: str) -> float:
    """Prompt until the user enters a positive numeric value."""
    while True:
        value = input(prompt).strip()
        try:
            number = float(value)
        except ValueError:
            print("Enter a valid number.")
            continue

        if number <= 0.0:
            print("Enter a value greater than zero.")
            continue

        return number


def choose_new_bus_number(
    poi_bus: int,
    existing_by_poi: Dict[int, dict],
    used_new_buses: Set[int],
) -> int:
    """
    Preserve an existing POI-to-new-bus mapping when available. Otherwise,
    create a deterministic unique six-digit data-center bus automatically.
    """
    existing = existing_by_poi.get(int(poi_bus), {})
    existing_new_bus = existing.get("new_bus")

    if existing_new_bus is not None:
        candidate = int(existing_new_bus)
        if 100000 <= candidate <= 999999 and candidate not in used_new_buses:
            return candidate

    # Use POI * 100 when that naturally creates a six-digit bus.
    candidate = int(poi_bus) * 100
    if 100000 <= candidate <= 999999 and candidate not in used_new_buses:
        return candidate

    # Small IEEE-style bus numbers use the 200000 range.
    candidate = 200000 + abs(int(poi_bus))
    while candidate in used_new_buses or candidate > 999999:
        candidate += 1
        if candidate > 999999:
            candidate = 100000

    return candidate


def collect_poi_inputs_and_update_json(config_path: Path) -> dict:
    """
    Ask for the POIs to study, update the JSON configuration, and save it.

    Input order:
      1. Number of POIs.
      2. POI bus number for every POI.
      3. Maximum MW capacity to test for every POI.

    Existing non-POI settings remain unchanged.
    """
    with config_path.open("r", encoding="utf-8") as stream:
        config = json.load(stream)

    existing_pois = config.get("pois", [])
    existing_by_poi = {
        int(item["bus"]): item
        for item in existing_pois
        if "bus" in item
    }

    default_power_factor = float(
        config.get("data_center", {}).get("power_factor", 0.97)
    )

    print("\n" + "=" * 79)
    print("POI STUDY INPUTS")
    print("=" * 79)

    poi_count = prompt_int("How many POIs do you want to test? ", minimum=1)

    entered = []
    used_poi_buses: Set[int] = set()

    # For each POI, ask for its bus number and then its MW capacity.
    for index in range(1, poi_count + 1):
        while True:
            poi_bus = prompt_int(
                "Enter POI {} bus number: ".format(index),
                minimum=1,
            )
            if poi_bus in used_poi_buses:
                print("POI bus {} was already entered.".format(poi_bus))
                continue
            used_poi_buses.add(poi_bus)
            break

        mw_capacity = prompt_positive_float(
            "Enter maximum MW capacity to test for POI {} (bus {}): ".format(
                index, poi_bus
            )
        )
        entered.append({"bus": poi_bus, "mw": mw_capacity})

    used_new_buses: Set[int] = set()
    updated_pois = []

    for index, item in enumerate(entered, start=1):
        poi_bus = int(item["bus"])
        existing = existing_by_poi.get(poi_bus, {})
        new_bus = choose_new_bus_number(
            poi_bus=poi_bus,
            existing_by_poi=existing_by_poi,
            used_new_buses=used_new_buses,
        )
        used_new_buses.add(new_bus)

        updated_pois.append({
            "bus": poi_bus,
            "new_bus": new_bus,
            "load_id": str(existing.get("load_id", index)),
            "mw": float(item["mw"]),
            "power_factor": float(
                existing.get("power_factor", default_power_factor)
            ),
        })

    config["pois"] = updated_pois

    # Always persist generator reactive-limit enforcement in the JSON.
    config["fdns_options"] = enable_var_limits(
        config.get("fdns_options", [1, 0, 0, 1, 1, 0, 99, 0])
    )

    # Keep maximum_test_mw valid even when an entered starting capacity is
    # above the value previously stored in the JSON.
    largest_entered_mw = max(item["mw"] for item in updated_pois)
    config["maximum_test_mw"] = max(
        float(config.get("maximum_test_mw", largest_entered_mw)),
        largest_entered_mw,
    )

    write_json(config_path, config)

    print("\nJSON configuration updated: {}".format(config_path))
    print("POIs that will be tested:")
    for item in updated_pois:
        print(
            "  POI bus {} -> data-center bus {} -> {:.4f} MW at PF {:.4f}"
            .format(
                item["bus"],
                item["new_bus"],
                item["mw"],
                item["power_factor"],
            )
        )

    return config


def write_json(path: Path, data) -> None:
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with path.open("w", encoding="utf-8") as stream:
        json.dump(
            data,
            stream,
            indent=2,
        )


# =============================================================================
# STANDALONE IDE BASE-CASE SELECTION
# =============================================================================

def select_base_case_file(config: dict, config_path: Path) -> Path:
    """
    Resolve the base PSS/E SAV file when the script is run from an IDE.

    Selection order:
      1. Use config["sav_file"] when it points to an existing file.
      2. If sav_file is relative, resolve it relative to the JSON config folder.
      3. Otherwise, open a Windows file-selection dialog for the user.

    No power-flow, POI, redispatch, reporting, or output logic is changed.
    """
    configured_value = str(config.get("sav_file", "")).strip()

    if configured_value:
        configured_path = Path(configured_value).expanduser()

        if not configured_path.is_absolute():
            configured_path = (
                config_path.parent
                / configured_path
            )

        configured_path = configured_path.resolve()

        if configured_path.is_file():
            print(
                "Using base SAV file from configuration: {}"
                .format(configured_path)
            )
            return configured_path

        print(
            "Configured SAV file was not found: {}"
            .format(configured_path)
        )

    # Open a graphical file picker when the configured path is absent/invalid.
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as exc:
        raise FileNotFoundError(
            "The configured SAV file was not found, and tkinter is unavailable "
            "for selecting a replacement file. Update 'sav_file' in the JSON."
        ) from exc

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)

    initial_directory = config_path.parent

    selected_file = filedialog.askopenfilename(
        title="Select the base PSS/E SAV case",
        initialdir=str(initial_directory),
        filetypes=[
            ("PSS/E saved cases", "*.sav"),
            ("All files", "*.*"),
        ],
    )

    root.destroy()

    if not selected_file:
        raise FileNotFoundError(
            "No base PSS/E SAV case was selected."
        )

    selected_path = Path(selected_file).expanduser().resolve()

    if not selected_path.is_file():
        raise FileNotFoundError(
            "Selected SAV file was not found: {}"
            .format(selected_path)
        )

    print(
        "Selected base SAV file: {}"
        .format(selected_path)
    )

    return selected_path


# =============================================================================
# MAIN WORKFLOW
# =============================================================================

def safe_filename_part(value: str) -> str:
    """
    Convert a value into a filename-safe component.
    """
    cleaned = []

    for character in str(value):
        if character.isalnum() or character in ("-", "_"):
            cleaned.append(character)
        else:
            cleaned.append("_")

    result = "".join(cleaned).strip("_")

    if not result:
        return "POI"

    return result


def create_poi_output_path(
    base_output_path: Path,
    poi_bus: int,
    new_bus: int,
) -> Path:
    """
    Example:
        Base output:
            IEEE_39_with_data_centers.sav

        POI-specific output:
            IEEE_39_with_data_centers_POI_2_BUS_200000.sav
    """
    suffix = base_output_path.suffix

    if not suffix:
        suffix = ".sav"

    filename = "{}_POI_{}_BUS_{}{}".format(
        base_output_path.stem,
        safe_filename_part(str(poi_bus)),
        safe_filename_part(str(new_bus)),
        suffix,
    )

    return base_output_path.parent / filename


def create_poi_report_path(
    base_report_path: Path,
    poi_bus: int,
    new_bus: int,
) -> Path:
    """
    Create one JSON report filename for each POI.
    """
    suffix = base_report_path.suffix

    if not suffix:
        suffix = ".json"

    filename = "{}_POI_{}_BUS_{}{}".format(
        base_report_path.stem,
        safe_filename_part(str(poi_bus)),
        safe_filename_part(str(new_bus)),
        suffix,
    )

    return base_report_path.parent / filename


def run_single_poi_study(
    psspy,
    input_sav: Path,
    output_sav: Path,
    report_json: Path,
    poi: PoiLoad,
    config: dict,
) -> None:
    """
    Run one independent POI study.

    The original base SAV is reloaded before every POI study. Therefore,
    loads and redispatch from one POI do not carry into another POI case.
    """
    print("")
    print("=" * 79)
    print(
        "STARTING INDEPENDENT POI STUDY: POI {} -> NEW BUS {}"
        .format(
            poi.poi_bus,
            poi.new_bus,
        )
    )
    print("=" * 79)

    ierr = psspy.case(str(input_sav))
    check_ierr(
        ierr,
        "reload base case {}".format(input_sav),
    )

    # -------------------------------------------------------------------------
    # BASE-CASE SOLUTION FOR THIS POI STUDY
    # -------------------------------------------------------------------------

    solve_fnsl(psspy)

    swing_buses = find_swing_buses(psspy)

    base_swing_mw = get_total_swing_generation(
        psspy,
        swing_buses,
    )

    print("Swing bus(es): {}".format(swing_buses))
    print(
        "Base swing generation: {:.4f} MW"
        .format(base_swing_mw)
    )

    # Build the network graph from the original case.
    graph = build_in_service_adjacency(psspy)

    distances = shortest_hop_distances(
        graph=graph,
        sources=[poi.poi_bus],
    )

    scaling_generators = discover_scaling_generators(
        psspy=psspy,
        distances=distances,
        swing_buses=set(swing_buses),
        maximum_generator_count=int(
            config.get(
                "maximum_scaling_generators",
                3,
            )
        ),
        minimum_generator_count=int(
            config.get(
                "minimum_scaling_generators",
                2,
            )
        ),
    )

    print(
        "Selected the {} farthest scaling generator(s) for POI {}:"
        .format(
            len(scaling_generators),
            poi.poi_bus,
        )
    )

    for machine in scaling_generators:
        print(
            "  Bus {}, ID {}, distance={} hops, "
            "P={:.4f}, PMIN={:.4f}, PMAX={:.4f}"
            .format(
                machine.key.bus,
                machine.key.machine_id.strip(),
                machine.distance,
                machine.p,
                machine.pmin,
                machine.pmax,
            )
        )

    initial_generator_p = {
        machine.key: machine.p
        for machine in scaling_generators
    }

    # -------------------------------------------------------------------------
    # ADD ONLY THIS POI
    # -------------------------------------------------------------------------

    add_data_center_bus_and_jumper(
        psspy=psspy,
        poi_bus=poi.poi_bus,
        new_bus=poi.new_bus,
        jumper_id="1",
        jumper_x_pu=float(
            config.get(
                "jumper_x_pu",
                1.0e-5,
            )
        ),
    )

    add_load(
        psspy=psspy,
        bus_number=poi.new_bus,
        load_id=poi.load_id,
        mw=poi.mw,
        mvar=poi.mvar,
    )

    print(
        "Added POI {} -> new bus {}: "
        "{:.4f} MW, {:.4f} Mvar, PF={:.4f}"
        .format(
            poi.poi_bus,
            poi.new_bus,
            poi.mw,
            poi.mvar,
            poi.power_factor,
        )
    )

    # -------------------------------------------------------------------------
    # TEMPORARY SLACK PICKUP
    # -------------------------------------------------------------------------

    solve_fnsl(psspy)

    post_load_swing_mw = get_total_swing_generation(
        psspy,
        swing_buses,
    )

    temporary_slack_pickup_mw = (
        post_load_swing_mw
        - base_swing_mw
    )

    print(
        "Post-load swing generation: {:.4f} MW"
        .format(post_load_swing_mw)
    )

    print(
        "Temporary slack pickup: {:.4f} MW"
        .format(temporary_slack_pickup_mw)
    )

    # -------------------------------------------------------------------------
    # REDISPATCH FOR THIS POI ONLY
    # -------------------------------------------------------------------------

    redispatch_log = redispatch_to_restore_swing(
        psspy=psspy,
        machines=scaling_generators,
        swing_buses=swing_buses,
        base_swing_mw=base_swing_mw,
        tolerance_mw=float(
            config.get(
                "redispatch_tolerance_mw",
                0.25,
            )
        ),
        max_iterations=int(
            config.get(
                "max_redispatch_iterations",
                10,
            )
        ),
    )

    solve_fnsl(psspy)

    final_swing_mw = get_total_swing_generation(
        psspy,
        swing_buses,
    )

    # -------------------------------------------------------------------------
    # SAVE ONE CASE AND ONE REPORT FOR THIS POI
    # -------------------------------------------------------------------------

    output_sav.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    ierr = psspy.save(str(output_sav))
    check_ierr(
        ierr,
        "save POI-specific case {}".format(output_sav),
    )

    report = {
        "study_type": "Independent single-POI data-center study",

        "input_sav": str(input_sav),
        "output_sav": str(output_sav),

        "poi": {
            "poi_bus": poi.poi_bus,
            "new_bus": poi.new_bus,
            "load_id": poi.load_id.strip(),
            "mw": poi.mw,
            "power_factor": poi.power_factor,
            "mvar": poi.mvar,
        },

        "balancing_method": {
            "initial": (
                "The swing bus temporarily absorbs the active-power "
                "mismatch after this POI load is added."
            ),
            "final": (
                "The farthest reachable in-service non-swing generators "
                "are scaled proportionally within PMIN and PMAX."
            ),
            "reason": (
                "Each POI is studied independently from the original base "
                "case so that the effect of one POI does not carry into the "
                "study of another POI."
            ),
        },

        "swing_buses": swing_buses,

        "base_swing_generation_mw": base_swing_mw,
        "post_load_swing_generation_mw": post_load_swing_mw,
        "temporary_slack_pickup_mw": temporary_slack_pickup_mw,
        "final_swing_generation_mw": final_swing_mw,
        "final_swing_deviation_mw": (
            final_swing_mw
            - base_swing_mw
        ),

        "scaling_generators": [
            {
                "bus": machine.key.bus,
                "id": machine.key.machine_id.strip(),
                "distance_hops": machine.distance,
                "initial_p_mw": initial_generator_p[machine.key],
                "final_p_mw": machine.p,
                "change_mw": (
                    machine.p
                    - initial_generator_p[machine.key]
                ),
                "pmin_mw": machine.pmin,
                "pmax_mw": machine.pmax,
            }
            for machine in scaling_generators
        ],

        "redispatch_log": redispatch_log,
    }

    write_json(
        report_json,
        report,
    )

    print(
        "POI-specific case saved to: {}"
        .format(output_sav)
    )
    print(
        "POI-specific report saved to: {}"
        .format(report_json)
    )
    print(
        "Final swing deviation for POI {}: {:.4f} MW"
        .format(
            poi.poi_bus,
            final_swing_mw - base_swing_mw,
        )
    )




# =============================================================================
# 3. GENERAL HELPERS
# =============================================================================

def ensure_directory(path):
    if not os.path.isdir(path):
        os.makedirs(path)


def require_file(path, description):
    if not os.path.isfile(path):
        raise IOError("{} not found:\n{}".format(description, path))


def check_ierr(ierr, operation):
    """
    Accept both scalar ierr values and tuple-style PSS/E API returns.
    """
    raw_result = ierr

    if isinstance(ierr, tuple):
        if not ierr:
            ierr_code = 0
        else:
            ierr_code = int(ierr[0])
    else:
        ierr_code = int(ierr)

    if ierr_code != 0:
        raise RuntimeError(
            "{} failed with PSS(R)E ierr={}. Full return={!r}"
            .format(operation, ierr_code, raw_result)
        )


def flatten(values):
    if values is None:
        return []

    if isinstance(values, tuple):
        values = list(values)

    if isinstance(values, list):
        if len(values) == 1 and isinstance(values[0], (list, tuple)):
            return list(values[0])
        return list(values)

    return [values]


def get_field(api_result, operation):
    ierr, values = api_result
    check_ierr(ierr, operation)
    return flatten(values)


def clean_id(value):
    return str(value).strip()


def sanitize_name(value):
    text = str(value)

    for character in ("'", '"', "/", "\\", ":", ";", ",", " "):
        text = text.replace(character, "_")

    return text


def write_csv(path, fieldnames, rows):
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=fieldnames,
            lineterminator="\n"
        )
        writer.writeheader()

        for row in rows:
            writer.writerow(row)


def get_poi_bus():
    if POI_BUS is not None:
        return int(POI_BUS)

    while True:
        value = input("Enter the POI bus number: ").strip()

        try:
            return int(value)
        except ValueError:
            print("Enter a valid integer bus number.")



def remove_post_contingency_islands():
    """
    Disconnect all swingless islands created by the current contingency.

    PSS/E provides the dedicated ISLAND activity for this purpose. It is more
    reliable here than interpreting TREE return codes. The returned integer is
    the number of islands disconnected by PSS/E.

    Returns:
        (number_of_islands_removed, message)
    """
    if not hasattr(psspy, "island"):
        raise RuntimeError(
            "This PSS/E installation does not expose psspy.island()."
        )

    result = psspy.island()

    if isinstance(result, tuple):
        # Support installations that wrap the API return in a tuple.
        if not result:
            islands_removed = 0
        elif len(result) == 1:
            islands_removed = int(result[0])
        else:
            # Prefer the final numeric value when both ierr and count exist.
            numeric_values = [
                int(value)
                for value in result
                if isinstance(value, (int, float))
            ]
            islands_removed = numeric_values[-1] if numeric_values else 0
    else:
        islands_removed = int(result)

    if islands_removed < 0:
        raise RuntimeError(
            "psspy.island() returned an invalid value: {}"
            .format(islands_removed)
        )

    if islands_removed:
        return (
            islands_removed,
            "Automatically disconnected {} swingless island(s)"
            .format(islands_removed),
        )

    return 0, "No swingless islands detected"


def solve_power_flow():
    """
    Run FDNS with automatic generator QMIN/QMAX enforcement.

    PSS/E can return a nonzero ierr from FDNS for a warning or informational
    condition even when the final power flow has converged. Therefore, the
    convergence classification must be based on psspy.solved(), not on
    ``solve_ierr == 0``.

    Returns:
        converged: True when psspy.solved() reports a solved case.
        solve_ierr: Raw FDNS return code retained for diagnostics.
        solved_code: Raw psspy.solved() status.
    """
    options = enable_var_limits(FDNS_OPTIONS)
    solve_result = psspy.fdns(options)
    solve_ierr = (
        int(solve_result[0])
        if isinstance(solve_result, tuple)
        else int(solve_result)
    )
    solved_code = psspy.solved()

    # PSS/E solved status is the authoritative convergence indicator.
    converged = solved_code == 0

    if converged and solve_ierr != 0:
        print(
            "WARNING: FDNS returned ierr={} but psspy.solved()=0; "
            "the case is classified as CONVERGED."
            .format(solve_ierr)
        )

    return converged, solve_ierr, solved_code


# =============================================================================
# 4. NETWORK DATA
# =============================================================================

def get_bus_inventory():
    numbers = get_field(
        psspy.abusint(SID, 1, ["NUMBER"]),
        "abusint NUMBER"
    )
    types = get_field(
        psspy.abusint(SID, 1, ["TYPE"]),
        "abusint TYPE"
    )
    names = get_field(
        psspy.abuschar(SID, 1, ["NAME"]),
        "abuschar NAME"
    )
    base_kvs = get_field(
        psspy.abusreal(SID, 1, ["BASE"]),
        "abusreal BASE"
    )

    buses = {}

    for number, bus_type, name, base_kv in zip(
        numbers, types, names, base_kvs
    ):
        number = int(number)
        bus_type = int(bus_type)

        if bus_type == 4:
            continue

        buses[number] = {
            "number": number,
            "name": str(name).strip(),
            "type": bus_type,
            "base_kv": float(base_kv),
        }

    return buses


def get_branch_elements(flag, element_type):
    owner = 1
    ties = 3
    entry = 1

    from_buses = get_field(
        psspy.abrnint(
            SID, owner, ties, flag, entry, ["FROMNUMBER"]
        ),
        "abrnint {} FROMNUMBER".format(element_type)
    )
    to_buses = get_field(
        psspy.abrnint(
            SID, owner, ties, flag, entry, ["TONUMBER"]
        ),
        "abrnint {} TONUMBER".format(element_type)
    )
    statuses = get_field(
        psspy.abrnint(
            SID, owner, ties, flag, entry, ["STATUS"]
        ),
        "abrnint {} STATUS".format(element_type)
    )
    ids = get_field(
        psspy.abrnchar(
            SID, owner, ties, flag, entry, ["ID"]
        ),
        "abrnchar {} ID".format(element_type)
    )

    rows = []
    seen = set()

    for i, j, status, ckt in zip(
        from_buses, to_buses, statuses, ids
    ):
        if int(status) != 1:
            continue

        i = int(i)
        j = int(j)
        ckt = clean_id(ckt)

        key = (min(i, j), max(i, j), ckt)

        if key in seen:
            continue

        seen.add(key)

        rows.append({
            "element_type": element_type,
            "from_bus": i,
            "to_bus": j,
            "ckt": ckt,
        })

    return rows


def get_generators():
    buses = get_field(
        psspy.amachint(SID, 1, ["NUMBER"]),
        "amachint NUMBER"
    )
    statuses = get_field(
        psspy.amachint(SID, 1, ["STATUS"]),
        "amachint STATUS"
    )
    ids = get_field(
        psspy.amachchar(SID, 1, ["ID"]),
        "amachchar ID"
    )

    rows = []
    seen = set()

    for bus, status, machine_id in zip(buses, statuses, ids):
        if int(status) != 1:
            continue

        bus = int(bus)
        machine_id = clean_id(machine_id)
        key = (bus, machine_id)

        if key in seen:
            continue

        seen.add(key)

        rows.append({
            "element_type": "GENERATOR",
            "bus": bus,
            "id": machine_id,
        })

    return rows


def canonical_branch_key(from_bus, to_bus, ckt):
    return (
        min(int(from_bus), int(to_bus)),
        max(int(from_bus), int(to_bus)),
        clean_id(ckt),
    )


# =============================================================================
# 5. RADIUS SEARCH
# =============================================================================

def build_adjacency(lines, transformers):
    adjacency = {}

    for element in list(lines) + list(transformers):
        i = element["from_bus"]
        j = element["to_bus"]

        adjacency.setdefault(i, set()).add(j)
        adjacency.setdefault(j, set()).add(i)

    return adjacency


def find_buses_within_radius(poi_bus, adjacency, radius):
    distances = {poi_bus: 0}
    queue = deque([poi_bus])

    while queue:
        current = queue.popleft()
        distance = distances[current]

        if distance >= radius:
            continue

        for neighbor in sorted(adjacency.get(current, set())):
            if neighbor in distances:
                continue

            distances[neighbor] = distance + 1
            queue.append(neighbor)

    return distances


def equipment_in_scope(element, subsystem_buses):
    from_inside = element["from_bus"] in subsystem_buses
    to_inside = element["to_bus"] in subsystem_buses

    if INTERNAL_ELEMENTS_ONLY:
        return from_inside and to_inside

    return from_inside or to_inside


def monitor_element(element, subsystem_buses):
    from_inside = element["from_bus"] in subsystem_buses
    to_inside = element["to_bus"] in subsystem_buses

    if MONITOR_BOUNDARY_ELEMENTS:
        return from_inside or to_inside

    return from_inside and to_inside


# =============================================================================
# 6. CREATE SUB, CON, AND MON FILES
# =============================================================================

def write_sub_file(path, subsystem_name, bus_distances):
    with open(path, "w") as handle:
        handle.write("SUBSYSTEM '{}'\n".format(subsystem_name))

        for bus in sorted(bus_distances):
            handle.write("  BUS {}\n".format(bus))

        # First END closes the SUBSYSTEM block.
        handle.write("END\n")
        # Second END closes the subsystem-description file.
        handle.write("END\n")


def write_mon_file(path, subsystem_name):
    with open(path, "w") as handle:
        handle.write(
            "MONITOR BRANCHES IN SUBSYSTEM {}\n".format(subsystem_name)
        )
        handle.write(
            "MONITOR VOLTAGE RANGE SUBSYSTEM {} {:.2f} {:.2f}\n".format(
                subsystem_name,
                LOW_VOLTAGE_LIMIT,
                HIGH_VOLTAGE_LIMIT
            )
        )
        handle.write("END\n")


def write_con_file(
    path,
    lines,
    transformers,
    generators,
    subsystem_buses
):
    line_count = 0
    transformer_count = 0
    generator_count = 0

    with open(path, "w") as handle:
        if INCLUDE_LINE_CONTINGENCIES:
            for element in lines:
                if not equipment_in_scope(element, subsystem_buses):
                    continue

                name = sanitize_name(
                    "LINE_{}_{}_{}".format(
                        element["from_bus"],
                        element["to_bus"],
                        element["ckt"]
                    )
                )

                handle.write("CONTINGENCY '{}'\n".format(name))
                handle.write(
                    "  OPEN BRANCH FROM BUS {} TO BUS {} CKT '{}'\n".format(
                        element["from_bus"],
                        element["to_bus"],
                        element["ckt"]
                    )
                )
                handle.write("END\n\n")
                line_count += 1

        if INCLUDE_TRANSFORMER_CONTINGENCIES:
            for element in transformers:
                if not equipment_in_scope(element, subsystem_buses):
                    continue

                name = sanitize_name(
                    "XFMR_{}_{}_{}".format(
                        element["from_bus"],
                        element["to_bus"],
                        element["ckt"]
                    )
                )

                handle.write("CONTINGENCY '{}'\n".format(name))
                handle.write(
                    "  OPEN BRANCH FROM BUS {} TO BUS {} CKT '{}'\n".format(
                        element["from_bus"],
                        element["to_bus"],
                        element["ckt"]
                    )
                )
                handle.write("END\n\n")
                transformer_count += 1

        if INCLUDE_GENERATOR_CONTINGENCIES:
            for generator in generators:
                if generator["bus"] not in subsystem_buses:
                    continue

                name = sanitize_name(
                    "GEN_{}_{}".format(
                        generator["bus"],
                        generator["id"]
                    )
                )

                handle.write("CONTINGENCY '{}'\n".format(name))
                handle.write(
                    "  REMOVE UNIT '{}' FROM BUS {}\n".format(
                        generator["id"],
                        generator["bus"]
                    )
                )
                handle.write("END\n\n")
                generator_count += 1

        handle.write("END\n")

    return line_count, transformer_count, generator_count


# =============================================================================
# 7. PARSE GENERATED CON FILE
# =============================================================================

def parse_contingencies(con_file):
    contingencies = []
    current_name = None
    current_actions = []

    contingency_pattern = re.compile(
        r"^\s*CONTINGENCY\s+['\"]([^'\"]+)['\"]",
        re.IGNORECASE
    )
    branch_pattern = re.compile(
        r"^\s*OPEN\s+BRANCH\s+FROM\s+BUS\s+(-?\d+)"
        r"\s+TO\s+BUS\s+(-?\d+)\s+CKT\s+['\"]([^'\"]+)['\"]",
        re.IGNORECASE
    )
    generator_pattern = re.compile(
        r"^\s*REMOVE\s+UNIT\s+['\"]([^'\"]+)['\"]"
        r"\s+FROM\s+BUS\s+(-?\d+)",
        re.IGNORECASE
    )

    with open(con_file, "r") as handle:
        for raw_line in handle:
            line = raw_line.strip()

            if not line:
                continue

            match = contingency_pattern.match(line)

            if match:
                if current_name is not None:
                    contingencies.append({
                        "name": current_name,
                        "actions": current_actions,
                    })

                current_name = match.group(1)
                current_actions = []
                continue

            match = branch_pattern.match(line)

            if match and current_name is not None:
                current_actions.append({
                    "action_type": "BRANCH",
                    "from_bus": int(match.group(1)),
                    "to_bus": int(match.group(2)),
                    "ckt": clean_id(match.group(3)),
                })
                continue

            match = generator_pattern.match(line)

            if match and current_name is not None:
                current_actions.append({
                    "action_type": "GENERATOR",
                    "id": clean_id(match.group(1)),
                    "bus": int(match.group(2)),
                })
                continue

            if line.upper() == "END" and current_name is not None:
                contingencies.append({
                    "name": current_name,
                    "actions": current_actions,
                })
                current_name = None
                current_actions = []

    if current_name is not None:
        contingencies.append({
            "name": current_name,
            "actions": current_actions,
        })

    contingencies = [
        item for item in contingencies
        if item["actions"]
    ]

    if not contingencies:
        raise RuntimeError("No contingencies parsed from {}".format(con_file))

    return contingencies


# =============================================================================
# 8. DFAX AND ACCC
# =============================================================================


def validate_input_file_endings(sub_file, mon_file, con_file):
    """Prevent PSS(R)E from switching to interactive terminal input."""
    with open(sub_file, "r") as handle:
        sub_lines = [
            line.strip().upper()
            for line in handle
            if line.strip()
        ]

    if len(sub_lines) < 2 or sub_lines[-2:] != ["END", "END"]:
        raise RuntimeError(
            "SUB file must end with two END records:\n{}".format(sub_file)
        )

    for file_path, label in (
        (mon_file, "MON"),
        (con_file, "CON"),
    ):
        with open(file_path, "r") as handle:
            lines = [
                line.strip().upper()
                for line in handle
                if line.strip()
            ]

        if not lines or lines[-1] != "END":
            raise RuntimeError(
                "{} file must end with END:\n{}".format(label, file_path)
            )


def run_dfax(sub_file, mon_file, con_file, dfx_file):
    """
    Use the same DFAX command as the provided working reference:
        psspy.dfax([0, 1], sub, mon, con, dfx)
    """
    print("Calling psspy.dfax now...")

    ierr = psspy.dfax(
        DFAX_OPTIONS,
        sub_file,
        mon_file,
        con_file,
        dfx_file
    )

    print("psspy.dfax returned ierr={}".format(ierr))
    check_ierr(ierr, "psspy.dfax")


def run_accc(dfx_file, acc_file, subsystem_label):
    """
    Use the same ACCC command signature as the provided working reference:
        accc_with_dsp_3(tol, options, label, dfx, acc, "", "", "")
    """
    if not hasattr(psspy, "accc_with_dsp_3"):
        raise RuntimeError(
            "psspy.accc_with_dsp_3 is not available in this installation."
        )

    ierr = psspy.accc_with_dsp_3(
        ACCC_TOLERANCE,
        ACCC_OPTIONS,
        subsystem_label,
        dfx_file,
        acc_file,
        "",
        "",
        ""
    )

    check_ierr(ierr, "psspy.accc_with_dsp_3")
    return "accc_with_dsp_3"



def normalize_contingency_label(value) -> str:
    """Normalize contingency labels for reliable ACC-to-CON matching."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value).strip().strip("'").strip('"').upper()


def _status_value_to_converged(value):
    """
    Convert common PSS/E ACC convergence representations to True/False.

    Returns None when the value cannot be interpreted safely.
    """
    if value is None:
        return None

    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        # ACC convergence flags normally use zero for success.
        return int(value) == 0

    text_value = str(value).strip().upper()

    converged_values = {
        "", "0", "OK", "YES", "Y", "TRUE", "T",
        "CONVERGED", "CONV", "SOLVED", "SUCCESS",
    }
    failed_values = {
        "1", "NO", "N", "FALSE", "F",
        "NOT CONVERGED", "NONCONVERGED", "NON-CONVERGED",
        "FAILED", "FAIL", "DIVERGED", "BLOWN UP",
        "ISLANDED", "SINGULAR",
    }

    if text_value in converged_values:
        return True
    if text_value in failed_values:
        return False

    if "NOT CONV" in text_value or "NONCONV" in text_value:
        return False
    if "CONVERGED" in text_value or "SOLVED" in text_value:
        return True

    return None


def read_accc_convergence_statuses(acc_file):
    """
    Read convergence statuses directly from the native PSS/E ACC file.

    The function is intentionally tolerant of differences between PSS/E
    releases. It first examines the ACCC summary for common convergence fields.
    When a summary-level flag is unavailable, it attempts to inspect each ACCC
    solution object.

    Returns:
        Dictionary keyed by normalized contingency label. Each value contains:
            converged: True/False
            raw_status: original ACC processor value
            source: field/API used
    """
    try:
        import pssarrays
    except ImportError as exc:
        raise RuntimeError(
            "pssarrays could not be imported, so the ACC file cannot be "
            "processed automatically."
        ) from exc

    summary = pssarrays.accc_summary(str(acc_file))

    label_fields = (
        "colabel", "colabels", "contingency", "contingencies",
        "contingency_label", "contingency_labels",
    )
    status_fields = (
        "cnvflag", "cnvflags", "convflag", "convflags",
        "converged", "convergence", "solution_status",
        "solved", "status",
    )

    labels = None
    label_field_used = None

    for field in label_fields:
        if hasattr(summary, field):
            candidate = getattr(summary, field)
            if candidate is not None:
                try:
                    candidate = list(candidate)
                except TypeError:
                    candidate = [candidate]
                if candidate:
                    labels = candidate
                    label_field_used = field
                    break

    if not labels:
        raise RuntimeError(
            "The ACCC summary did not expose contingency labels. "
            "Available fields: {}"
            .format(", ".join(sorted(name for name in dir(summary)
                                     if not name.startswith("_"))))
        )

    statuses = {}

    # Preferred path: one summary convergence field aligned with colabel.
    for field in status_fields:
        if not hasattr(summary, field):
            continue

        raw_values = getattr(summary, field)

        if raw_values is None:
            continue

        try:
            raw_values = list(raw_values)
        except TypeError:
            raw_values = [raw_values]

        if len(raw_values) != len(labels):
            continue

        interpreted_count = 0

        for label, raw_value in zip(labels, raw_values):
            converged = _status_value_to_converged(raw_value)
            if converged is None:
                continue

            interpreted_count += 1
            statuses[normalize_contingency_label(label)] = {
                "converged": converged,
                "raw_status": raw_value,
                "source": "accc_summary.{}".format(field),
            }

        if interpreted_count:
            print(
                "Read ACC convergence for {} contingencies using {} and {}."
                .format(interpreted_count, label_field_used, field)
            )
            return statuses

    # Fallback: inspect each native ACC solution object.
    for label in labels:
        normalized_label = normalize_contingency_label(label)
        solution = None

        attempts = (
            lambda: pssarrays.accc_solution(str(acc_file), label),
            lambda: pssarrays.accc_solution(
                str(acc_file), label, stype="contingency"
            ),
        )

        for attempt in attempts:
            try:
                solution = attempt()
                break
            except (TypeError, AttributeError, RuntimeError):
                continue

        if solution is None:
            continue

        for field in status_fields + ("ierr",):
            if not hasattr(solution, field):
                continue

            raw_value = getattr(solution, field)
            converged = _status_value_to_converged(raw_value)

            if converged is None:
                continue

            statuses[normalized_label] = {
                "converged": converged,
                "raw_status": raw_value,
                "source": "accc_solution.{}".format(field),
            }
            break

    if not statuses:
        raise RuntimeError(
            "The ACC file was read, but no convergence flag could be found. "
            "Summary fields: {}"
            .format(", ".join(sorted(name for name in dir(summary)
                                     if not name.startswith("_"))))
        )

    print(
        "Read ACC convergence for {} contingencies from solution objects."
        .format(len(statuses))
    )
    return statuses



# =============================================================================
# 9. DIRECT PSSPY OUTAGE COMMANDS
# =============================================================================

def trip_line(action):
    return psspy.branch_chng_3(
        action["from_bus"],
        action["to_bus"],
        action["ckt"],
        [0, _i, _i, _i, _i, _i],
        [_f] * 12,
        [_f] * 12,
        _s
    )


def trip_transformer(action):
    """
    Trip a two-winding transformer by setting its status to zero.

    PSS/E 35.6 two_winding_chng_6 expects:
      argument 4: 16 integer values
      argument 5: 21 real values
      argument 6: a real ratings sequence

    The previous code passed character defaults in argument 6, which caused:
        must be real number, not str
    """
    intgar = [_i] * 16
    intgar[0] = 0

    realar = [_f] * 21
    ratings = [_f] * 12

    return psspy.two_winding_chng_6(
        action["from_bus"],
        action["to_bus"],
        action["ckt"],
        intgar,
        realar,
        ratings,
    )


def trip_generator(action):
    return psspy.machine_chng_2(
        action["bus"],
        action["id"],
        [0, _i, _i, _i, _i, _i],
        [_f] * 17
    )


def apply_contingency(actions, transformer_keys):
    for action in actions:
        if action["action_type"] == "GENERATOR":
            check_ierr(
                trip_generator(action),
                "Trip generator {} at bus {}".format(
                    action["id"],
                    action["bus"]
                )
            )
            continue

        key = canonical_branch_key(
            action["from_bus"],
            action["to_bus"],
            action["ckt"]
        )

        if key in transformer_keys:
            ierr = trip_transformer(action)
            label = "transformer"
        else:
            ierr = trip_line(action)
            label = "line"

        check_ierr(
            ierr,
            "Trip {} {}-{}-{}".format(
                label,
                action["from_bus"],
                action["to_bus"],
                action["ckt"]
            )
        )


# =============================================================================
# 10. MONITORING AND REPORTING
# =============================================================================

def get_rating(element):
    ierr, rating = psspy.brndat(
        element["from_bus"],
        element["to_bus"],
        element["ckt"],
        THERMAL_RATING
    )

    if ierr == 0:
        return float(rating)

    ierr, rating = psspy.brndat(
        element["to_bus"],
        element["from_bus"],
        element["ckt"],
        THERMAL_RATING
    )

    if ierr == 0:
        return float(rating)

    return None


def build_monitored_elements(lines, transformers, subsystem_buses):
    monitored = []

    for element in list(lines) + list(transformers):
        if not monitor_element(element, subsystem_buses):
            continue

        rating = get_rating(element)

        if rating is None or rating <= 0.0:
            continue

        row = dict(element)
        row["rating_mva"] = rating
        monitored.append(row)

    return monitored


def get_terminal_mva(element):
    from_mva = None
    to_mva = None

    ierr, value = psspy.brnmsc(
        element["from_bus"],
        element["to_bus"],
        element["ckt"],
        "MVA"
    )

    if ierr == 0:
        from_mva = abs(float(value))

    ierr, value = psspy.brnmsc(
        element["to_bus"],
        element["from_bus"],
        element["ckt"],
        "MVA"
    )

    if ierr == 0:
        to_mva = abs(float(value))

    valid = [
        value for value in (from_mva, to_mva)
        if value is not None
    ]

    if not valid:
        return None, None, None

    return from_mva, to_mva, max(valid)


def screen_voltages(
    contingency_name,
    subsystem_buses,
    bus_inventory
):
    rows = []

    for bus in sorted(subsystem_buses):
        ierr, voltage = psspy.busdat(bus, "PU")

        if ierr != 0:
            continue

        voltage = float(voltage)

        if voltage < LOW_VOLTAGE_LIMIT:
            violation = "LOW_VOLTAGE"
            limit = LOW_VOLTAGE_LIMIT
            deviation = LOW_VOLTAGE_LIMIT - voltage
        elif voltage > HIGH_VOLTAGE_LIMIT:
            violation = "HIGH_VOLTAGE"
            limit = HIGH_VOLTAGE_LIMIT
            deviation = voltage - HIGH_VOLTAGE_LIMIT
        else:
            continue

        data = bus_inventory.get(bus, {})

        rows.append({
            "contingency": contingency_name,
            "violation_type": violation,
            "bus_number": bus,
            "bus_name": data.get("name", ""),
            "base_kv": data.get("base_kv", ""),
            "voltage_pu": round(voltage, 6),
            "limit_pu": limit,
            "deviation_from_limit_pu": round(deviation, 6),
        })

    return rows


def screen_flows(contingency_name, monitored_elements):
    rows = []

    for element in monitored_elements:
        from_mva, to_mva, maximum_mva = get_terminal_mva(element)

        if maximum_mva is None:
            continue

        loading = 100.0 * maximum_mva / element["rating_mva"]

        if loading <= THERMAL_LIMIT_PERCENT:
            continue

        rows.append({
            "contingency": contingency_name,
            "element_type": element["element_type"],
            "from_bus": element["from_bus"],
            "to_bus": element["to_bus"],
            "ckt": element["ckt"],
            "from_end_mva": (
                round(from_mva, 6) if from_mva is not None else ""
            ),
            "to_end_mva": (
                round(to_mva, 6) if to_mva is not None else ""
            ),
            "maximum_terminal_mva": round(maximum_mva, 6),
            "rating_type": THERMAL_RATING,
            "rating_mva": round(element["rating_mva"], 6),
            "loading_percent": round(loading, 6),
            "overload_percent": round(
                loading - THERMAL_LIMIT_PERCENT,
                6
            ),
        })

    return rows


def get_case_extremes(subsystem_buses, monitored_elements):
    voltages = []
    loadings = []

    for bus in subsystem_buses:
        ierr, voltage = psspy.busdat(bus, "PU")

        if ierr == 0:
            voltages.append(float(voltage))

    for element in monitored_elements:
        _, _, maximum_mva = get_terminal_mva(element)

        if maximum_mva is not None:
            loadings.append(
                100.0 * maximum_mva / element["rating_mva"]
            )

    return (
        round(min(voltages), 6) if voltages else "",
        round(max(voltages), 6) if voltages else "",
        round(max(loadings), 6) if loadings else "",
    )


def write_bus_report(path, poi_bus, bus_distances, bus_inventory):
    rows = []

    for bus in sorted(
        bus_distances,
        key=lambda item: (bus_distances[item], item)
    ):
        data = bus_inventory.get(bus, {})

        rows.append({
            "poi_bus": poi_bus,
            "bus_number": bus,
            "bus_name": data.get("name", ""),
            "base_kv": data.get("base_kv", ""),
            "distance_from_poi": bus_distances[bus],
        })

    write_csv(
        path,
        [
            "poi_bus",
            "bus_number",
            "bus_name",
            "base_kv",
            "distance_from_poi",
        ],
        rows
    )


def write_equipment_report(
    path,
    lines,
    transformers,
    subsystem_buses
):
    rows = []

    for element in list(lines) + list(transformers):
        rows.append({
            "element_type": element["element_type"],
            "from_bus": element["from_bus"],
            "to_bus": element["to_bus"],
            "ckt": element["ckt"],
            "from_inside_subsystem": (
                element["from_bus"] in subsystem_buses
            ),
            "to_inside_subsystem": (
                element["to_bus"] in subsystem_buses
            ),
            "included_in_con": equipment_in_scope(
                element,
                subsystem_buses
            ),
            "included_in_monitoring": monitor_element(
                element,
                subsystem_buses
            ),
        })

    write_csv(
        path,
        [
            "element_type",
            "from_bus",
            "to_bus",
            "ckt",
            "from_inside_subsystem",
            "to_inside_subsystem",
            "included_in_con",
            "included_in_monitoring",
        ],
        rows
    )




# =============================================================================
# COMBINED CONTINGENCY DRIVER
# =============================================================================

def run_contingency_analysis(psspy_module, case_file: Path, poi_bus: int, output_root: Path, config: dict) -> dict:
    """Run the complete N-1 workflow on the already modified POI SAV case."""
    global psspy, _i, _f, _s
    global BUS_RADIUS, SUBSYSTEM_NAME_PREFIX
    global LOW_VOLTAGE_LIMIT, HIGH_VOLTAGE_LIMIT
    global INCLUDE_LINE_CONTINGENCIES, INCLUDE_TRANSFORMER_CONTINGENCIES
    global INCLUDE_GENERATOR_CONTINGENCIES, INTERNAL_ELEMENTS_ONLY
    global MONITOR_BOUNDARY_ELEMENTS, THERMAL_RATING
    global THERMAL_LIMIT_PERCENT, FDNS_OPTIONS, DFAX_OPTIONS
    global ACCC_TOLERANCE, ACCC_OPTIONS, SID

    psspy = psspy_module
    _i = psspy.getdefaultint()
    _f = psspy.getdefaultreal()
    _s = psspy.getdefaultchar()

    BUS_RADIUS = int(config.get("contingency_bus_radius", 5))
    SUBSYSTEM_NAME_PREFIX = str(config.get("subsystem_name_prefix", "Radius"))
    LOW_VOLTAGE_LIMIT = float(config.get("low_voltage_limit", 0.92))
    HIGH_VOLTAGE_LIMIT = float(config.get("high_voltage_limit", 1.05))
    INCLUDE_LINE_CONTINGENCIES = bool(config.get("include_line_contingencies", True))
    INCLUDE_TRANSFORMER_CONTINGENCIES = bool(config.get("include_transformer_contingencies", True))
    INCLUDE_GENERATOR_CONTINGENCIES = bool(config.get("include_generator_contingencies", True))
    INTERNAL_ELEMENTS_ONLY = bool(config.get("internal_elements_only", False))
    MONITOR_BOUNDARY_ELEMENTS = bool(config.get("monitor_boundary_elements", True))
    THERMAL_RATING = str(config.get("thermal_rating", "RATEA"))
    THERMAL_LIMIT_PERCENT = float(config.get("thermal_limit_percent", 100.0))
    FDNS_OPTIONS = enable_var_limits(
        config.get("fdns_options", [1, 0, 0, 1, 1, 0, 99, 0])
    )
    config["fdns_options"] = list(FDNS_OPTIONS)
    DFAX_OPTIONS = list(config.get("dfax_options", [0, 1]))
    ACCC_TOLERANCE = float(config.get("accc_tolerance", 0.5))
    ACCC_OPTIONS = list(config.get("accc_options", [0, 0, 0, 1, 0, 1, 1, 0, 0, 0, 0]))
    SID = -1

    print(
        "Generator VAR limits set to Apply automatically: "
        "machine QMIN/QMAX will be enforced using automatic timing "
        "in FNSL and FDNS."
    )

    case_file = str(Path(case_file).expanduser().resolve())
    output_root = Path(output_root).expanduser().resolve()

    require_file(case_file, "Modified saved case")

    # POI is supplied by the combined load-addition workflow.
    poi_bus = int(poi_bus)

    subsystem_name = "{}{}Bus_{}".format(
        SUBSYSTEM_NAME_PREFIX,
        BUS_RADIUS,
        poi_bus
    )

    output_dir = os.path.join(
        str(output_root),
        subsystem_name
    )

    ensure_directory(output_dir)

    sub_file = os.path.join(output_dir, subsystem_name + ".sub")
    con_file = os.path.join(output_dir, subsystem_name + ".con")
    mon_file = os.path.join(output_dir, subsystem_name + ".mon")
    dfx_file = os.path.join(output_dir, subsystem_name + ".dfx")
    acc_file = os.path.join(output_dir, subsystem_name + ".acc")

    solved_base_file = os.path.join(output_dir, "_SOLVED_BASE.sav")
    run_log_file = os.path.join(output_dir, "accc_run.log")

    bus_report_file = os.path.join(
        output_dir,
        "subsystem_buses.csv"
    )
    equipment_report_file = os.path.join(
        output_dir,
        "equipment_inventory.csv"
    )
    summary_file = os.path.join(
        output_dir,
        "contingency_summary.csv"
    )
    voltage_file = os.path.join(
        output_dir,
        "voltage_violations.csv"
    )
    flow_file = os.path.join(
        output_dir,
        "flow_violations.csv"
    )
    failure_file = os.path.join(
        output_dir,
        "failed_or_nonconverged.csv"
    )
    islanding_file = os.path.join(
        output_dir,
        "islanding_events.csv"
    )

    # IMPORTANT:
    # Keep PSS(R)E prompts and progress visible in the console while DFAX and
    # ACCC are running. Redirecting prompt output to a file can make an
    # overwrite/input prompt look like the program is frozen.
    #
    # Remove stale output files so PSS(R)E does not wait for overwrite input.
    for stale_file in (
        dfx_file,
        acc_file,
        run_log_file,
    ):
        if os.path.isfile(stale_file):
            os.remove(stale_file)

    print("")
    print("Old DFX/ACC files removed.")
    print("PSS(R)E DFAX and ACCC messages will remain visible in this console.")

    print("Loading case:")
    print(case_file)

    check_ierr(psspy.case(case_file), "psspy.case")

    converged, solve_ierr, solved_code = solve_power_flow()

    if not converged:
        raise RuntimeError(
            "Base case did not converge. solve_ierr={}, solved_code={}".format(
                solve_ierr,
                solved_code
            )
        )

    check_ierr(
        psspy.save(solved_base_file),
        "Save solved base case"
    )

    bus_inventory = get_bus_inventory()

    if poi_bus not in bus_inventory:
        raise ValueError(
            "POI bus {} is not an in-service bus.".format(poi_bus)
        )

    # Correct branch selections:
    # FLAG=1 -> in-service non-transformer lines
    # FLAG=5 -> in-service two-winding transformers
    lines = get_branch_elements(1, "LINE")
    transformers = get_branch_elements(5, "TRANSFORMER_2W")
    generators = get_generators()

    adjacency = build_adjacency(lines, transformers)

    bus_distances = find_buses_within_radius(
        poi_bus,
        adjacency,
        BUS_RADIUS
    )

    subsystem_buses = set(bus_distances)

    write_sub_file(
        sub_file,
        subsystem_name,
        bus_distances
    )

    write_mon_file(
        mon_file,
        subsystem_name
    )

    line_count, transformer_count, generator_count = write_con_file(
        con_file,
        lines,
        transformers,
        generators,
        subsystem_buses
    )

    write_bus_report(
        bus_report_file,
        poi_bus,
        bus_distances,
        bus_inventory
    )

    write_equipment_report(
        equipment_report_file,
        lines,
        transformers,
        subsystem_buses
    )

    print("")
    print("Created contingency input files:")
    print(sub_file)
    print(con_file)
    print(mon_file)

    print("")
    print("Subsystem buses:           {}".format(len(subsystem_buses)))
    print("Line contingencies:        {}".format(line_count))
    print("Transformer contingencies: {}".format(transformer_count))
    print("Generator contingencies:   {}".format(generator_count))

    validate_input_file_endings(
        sub_file,
        mon_file,
        con_file
    )

    print("")
    print("Building DFAX...")
    print("SUB: {}".format(sub_file))
    print("MON: {}".format(mon_file))
    print("CON: {}".format(con_file))
    print("DFX: {}".format(dfx_file))
    print("Contingencies written: {}".format(
        line_count + transformer_count + generator_count
    ))

    dfax_start = time.time()

    run_dfax(
        sub_file,
        mon_file,
        con_file,
        dfx_file
    )

    print(
        "DFAX completed in {:.2f} seconds.".format(
            time.time() - dfax_start
        )
    )

    if not os.path.isfile(dfx_file):
        raise RuntimeError(
            "PSS(R)E returned from DFAX but the DFX file was not created:\n{}"
            .format(dfx_file)
        )

    print("Running ACCC...")

    accc_start = time.time()

    accc_api = run_accc(
        dfx_file,
        acc_file,
        subsystem_name
    )

    print(
        "ACCC completed in {:.2f} seconds using {}.".format(
            time.time() - accc_start,
            accc_api
        )
    )
    print("ACC file: {}".format(acc_file))

    # The native ACC processor is the source of truth for contingency
    # convergence. This is read automatically after every ACCC run.
    acc_convergence = read_accc_convergence_statuses(acc_file)

    # Native DFAX/ACCC is complete. Redirect the lengthy direct N-1 PSS(R)E
    # messages to a log while preserving the Python progress messages.
    psspy.report_output(2, run_log_file, [0, 0])
    psspy.progress_output(2, run_log_file, [0, 0])
    psspy.alert_output(2, run_log_file, [0, 0])
    # Do not redirect prompt_output. Unexpected prompts must remain visible.

    contingencies = parse_contingencies(con_file)

    transformer_keys = {
        canonical_branch_key(
            element["from_bus"],
            element["to_bus"],
            element["ckt"]
        )
        for element in transformers
    }

    monitored_elements = build_monitored_elements(
        lines,
        transformers,
        subsystem_buses
    )

    summary_rows = []
    voltage_rows = []
    flow_rows = []
    failure_rows = []
    islanding_rows = []

    # Base case.
    check_ierr(
        psspy.case(solved_base_file),
        "Reload solved base"
    )

    base_voltage_rows = screen_voltages(
        "BASE_CASE",
        subsystem_buses,
        bus_inventory
    )
    base_flow_rows = screen_flows(
        "BASE_CASE",
        monitored_elements
    )
    base_min_v, base_max_v, base_max_loading = get_case_extremes(
        subsystem_buses,
        monitored_elements
    )

    summary_rows.append({
        "contingency": "BASE_CASE",
        "converged": True,
        "convergence_source": "BASE_CASE",
        "acc_converged": True,
        "direct_fdns_converged": True,
        "acc_raw_status": "",
        "solve_ierr": 0,
        "solved_code": 0,
        "voltage_violation_count": len(base_voltage_rows),
        "flow_violation_count": len(base_flow_rows),
        "minimum_voltage_pu": base_min_v,
        "maximum_voltage_pu": base_max_v,
        "maximum_loading_percent": base_max_loading,
    })

    voltage_rows.extend(base_voltage_rows)
    flow_rows.extend(base_flow_rows)

    total = len(contingencies)

    for index, contingency in enumerate(contingencies, start=1):
        name = contingency["name"]
        normalized_name = normalize_contingency_label(name)
        acc_status = acc_convergence.get(normalized_name)
        acc_converged = (
            acc_status["converged"]
            if acc_status is not None
            else None
        )

        print("[{}/{}] {}".format(index, total, name))

        reload_ierr = psspy.case(solved_base_file)

        if reload_ierr != 0:
            failure_rows.append({
                "contingency": name,
                "failure_stage": "RELOAD_BASE",
                "ierr": reload_ierr,
                "solved_code": "",
                "message": "Could not reload solved base case",
            })
            continue

        try:
            apply_contingency(
                contingency["actions"],
                transformer_keys
            )
        except Exception as error:
            failure_rows.append({
                "contingency": name,
                "failure_stage": "OUTAGE_COMMAND_FAILED",
                "ierr": "",
                "solved_code": "",
                "message": (
                    "Contingency outage command was not applied; "
                    "this is not a power-flow non-convergence result. "
                    + str(error)
                ),
            })
            continue

        # Remove newly created islands before solving the retained main system.
        try:
            islands_removed, island_message = remove_post_contingency_islands()
        except Exception as error:
            failure_rows.append({
                "contingency": name,
                "failure_stage": "ISLAND_PROCESSING",
                "ierr": "",
                "solved_code": "",
                "message": str(error),
            })
            continue

        if islands_removed:
            print("  Island handling: {}".format(island_message))
            islanding_rows.append({
                "contingency": name,
                "islands_removed": islands_removed,
                "action": "DISCONNECTED_BY_PSSPY_ISLAND",
                "message": island_message,
            })

        converged, solve_ierr, solved_code = solve_power_flow()

        # Defensive retry: some PSS/E cases only expose the island condition
        # when the first solution attempt is made. Clear islands again and
        # retry once before classifying the contingency as non-converged.
        if not converged:
            try:
                retry_islands, retry_message = remove_post_contingency_islands()
            except Exception as error:
                retry_islands = 0
                retry_message = "Island retry failed: {}".format(error)

            if retry_islands:
                print("  Island retry: {}".format(retry_message))
                islands_removed += retry_islands
                islanding_rows.append({
                    "contingency": name,
                    "islands_removed": retry_islands,
                    "action": "DISCONNECTED_BY_PSSPY_ISLAND_AFTER_FDNS",
                    "message": retry_message,
                })
                converged, solve_ierr, solved_code = solve_power_flow()

        if not converged:
            # ACCC is authoritative. If ACC says this contingency converged,
            # do not report it as non-converged merely because the separate
            # direct FDNS diagnostic run could not reproduce the ACC solution.
            if acc_converged is True:
                summary_rows.append({
                    "contingency": name,
                    "converged": True,
                    "convergence_source": "ACCC",
                    "acc_converged": True,
                    "direct_fdns_converged": False,
                    "acc_raw_status": acc_status.get("raw_status", ""),
                    "solve_ierr": solve_ierr,
                    "solved_code": solved_code,
                    "voltage_violation_count": 0,
                    "flow_violation_count": 0,
                    "minimum_voltage_pu": "",
                    "maximum_voltage_pu": "",
                    "maximum_loading_percent": "",
                })

                print(
                    "  ACCC=CONVERGED; direct FDNS diagnostic did not solve. "
                    "Excel/CSV will use ACCC convergence."
                )
                continue

            final_converged = False
            convergence_source = (
                "ACCC"
                if acc_converged is False
                else "DIRECT_FDNS_FALLBACK"
            )

            summary_rows.append({
                "contingency": name,
                "converged": final_converged,
                "convergence_source": convergence_source,
                "acc_converged": (
                    acc_converged if acc_converged is not None else ""
                ),
                "direct_fdns_converged": False,
                "acc_raw_status": (
                    acc_status.get("raw_status", "")
                    if acc_status is not None else ""
                ),
                "solve_ierr": solve_ierr,
                "solved_code": solved_code,
                "voltage_violation_count": 0,
                "flow_violation_count": 0,
                "minimum_voltage_pu": "",
                "maximum_voltage_pu": "",
                "maximum_loading_percent": "",
            })

            failure_rows.append({
                "contingency": name,
                "failure_stage": "ACCC_NONCONVERGED" if acc_converged is False else "DIRECT_FDNS_UNSOLVED_NO_ACC_STATUS",
                "ierr": solve_ierr,
                "solved_code": solved_code,
                "message": (
                    "ACC processor reported non-convergence"
                    if acc_converged is False
                    else "No ACC convergence status was available and the direct FDNS diagnostic was unsolved"
                ),
            })
            continue

        case_voltage_rows = screen_voltages(
            name,
            subsystem_buses,
            bus_inventory
        )
        case_flow_rows = screen_flows(
            name,
            monitored_elements
        )
        min_v, max_v, max_loading = get_case_extremes(
            subsystem_buses,
            monitored_elements
        )

        final_converged = (
            acc_converged
            if acc_converged is not None
            else True
        )

        summary_rows.append({
            "contingency": name,
            "converged": final_converged,
            "convergence_source": (
                "ACCC" if acc_converged is not None else "DIRECT_FDNS_FALLBACK"
            ),
            "acc_converged": (
                acc_converged if acc_converged is not None else ""
            ),
            "direct_fdns_converged": True,
            "acc_raw_status": (
                acc_status.get("raw_status", "")
                if acc_status is not None else ""
            ),
            "solve_ierr": solve_ierr,
            "solved_code": solved_code,
            "voltage_violation_count": len(case_voltage_rows),
            "flow_violation_count": len(case_flow_rows),
            "minimum_voltage_pu": min_v,
            "maximum_voltage_pu": max_v,
            "maximum_loading_percent": max_loading,
        })

        voltage_rows.extend(case_voltage_rows)
        flow_rows.extend(case_flow_rows)

    summary_rows.sort(
        key=lambda row: (
            row["converged"] is False,
            row["voltage_violation_count"]
            + row["flow_violation_count"],
            float(row["maximum_loading_percent"])
            if row["maximum_loading_percent"] != ""
            else -1.0
        ),
        reverse=True
    )

    voltage_rows.sort(
        key=lambda row: row["deviation_from_limit_pu"],
        reverse=True
    )

    flow_rows.sort(
        key=lambda row: row["loading_percent"],
        reverse=True
    )

    write_csv(
        summary_file,
        [
            "contingency",
            "converged",
            "convergence_source",
            "acc_converged",
            "direct_fdns_converged",
            "acc_raw_status",
            "solve_ierr",
            "solved_code",
            "voltage_violation_count",
            "low_voltage_violation_count",
            "high_voltage_violation_count",
            "flow_violation_count",
            "minimum_voltage_pu",
            "maximum_voltage_pu",
            "maximum_loading_percent",
        ],
        summary_rows
    )

    write_csv(
        voltage_file,
        [
            "contingency",
            "violation_type",
            "bus_number",
            "bus_name",
            "base_kv",
            "voltage_pu",
            "limit_pu",
            "deviation_from_limit_pu",
        ],
        voltage_rows
    )

    write_csv(
        flow_file,
        [
            "contingency",
            "element_type",
            "from_bus",
            "to_bus",
            "ckt",
            "from_end_mva",
            "to_end_mva",
            "maximum_terminal_mva",
            "rating_type",
            "rating_mva",
            "loading_percent",
            "overload_percent",
        ],
        flow_rows
    )

    write_csv(
        islanding_file,
        [
            "contingency",
            "islands_removed",
            "action",
            "message",
        ],
        islanding_rows
    )

    write_csv(
        failure_file,
        [
            "contingency",
            "failure_stage",
            "ierr",
            "solved_code",
            "message",
        ],
        failure_rows
    )

    print("")
    print("Complete N-1 workflow finished.")
    print("Output folder:")
    print(output_dir)
    print("")
    print("Contingencies processed: {}".format(total))
    print("Voltage violation rows:  {}".format(len(voltage_rows)))
    print("Flow violation rows:     {}".format(len(flow_rows)))
    print("Islanding events handled: {}".format(len(islanding_rows)))
    print("Failed/non-converged:     {}".format(len(failure_rows)))

    low_voltage_rows = [
        row for row in voltage_rows
        if row.get("violation_type") == "LOW_VOLTAGE"
    ]
    high_voltage_rows = [
        row for row in voltage_rows
        if row.get("violation_type") == "HIGH_VOLTAGE"
    ]

    most_severe_low_voltage = low_voltage_rows[0] if low_voltage_rows else {}

    return {
        "output_dir": output_dir,
        "contingencies_processed": total,
        "voltage_violation_count": len(voltage_rows),
        "low_voltage_violation_count": len(low_voltage_rows),
        "high_voltage_violation_count": len(high_voltage_rows),
        "flow_violation_count": len(flow_rows),
        "failure_count": len(failure_rows),
        "islanding_event_count": len(islanding_rows),
        "islands_removed_count": sum(
            row["islands_removed"] for row in islanding_rows
        ),
        "has_voltage_violation": bool(voltage_rows),
        "has_low_voltage_violation": bool(low_voltage_rows),
        "has_high_voltage_violation": bool(high_voltage_rows),
        "has_flow_violation": bool(flow_rows),
        "has_nonconvergence": bool(failure_rows),
        "most_severe_low_voltage": most_severe_low_voltage,
        # Hosting capacity is limited specifically by the first LOW-voltage
        # violation. Flow and high-voltage violations remain in the reports,
        # but do not stop the incremental MW search.
        "acceptable_for_low_voltage": (
            len(low_voltage_rows) == 0
            and len(failure_rows) == 0
        ),
    }


def create_increment_output_path(
    base_path: Path,
    poi_bus: int,
    new_bus: int,
    mw: float,
    suffix: str,
) -> Path:
    """Create a unique filename for one POI/MW simulation step."""
    mw_label = (
        "{:.3f}".format(float(mw))
        .rstrip("0")
        .rstrip(".")
        .replace(".", "p")
    )
    filename = "{}_POI_{}_BUS_{}_MW_{}{}".format(
        base_path.stem,
        safe_filename_part(str(poi_bus)),
        safe_filename_part(str(new_bus)),
        mw_label,
        suffix,
    )
    return base_path.parent / filename


def write_hosting_capacity_summary(path: Path, rows: List[dict]) -> None:
    write_csv(
        str(path),
        [
            "poi_bus",
            "new_bus",
            "starting_mw",
            "requested_maximum_mw",
            "increment_mw",
            "maximum_deliverable_mw",
            "first_violating_mw",
            "limiting_reason",
            "triggering_contingency",
            "monitored_bus_number",
            "monitored_bus_name",
            "monitored_bus_base_kv",
            "minimum_voltage_pu",
            "low_voltage_limit_pu",
            "voltage_deviation_pu",
            "voltage_violation_count",
            "low_voltage_violation_count",
            "high_voltage_violation_count",
            "flow_violation_count",
            "failure_count",
            "last_acceptable_sav",
            "first_violating_sav",
            "first_violating_output_dir",
        ],
        rows,
    )


def write_deliverability_report_csv(path: Path, rows: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_csv(
        str(path),
        [
            "poi_bus",
            "new_bus",
            "maximum_deliverable_mw",
            "first_low_voltage_violating_mw",
            "triggering_contingency",
            "monitored_element_type",
            "monitored_bus_number",
            "monitored_bus_name",
            "monitored_bus_base_kv",
            "voltage_pu",
            "low_voltage_limit_pu",
            "voltage_deviation_pu",
            "limiting_reason",
            "first_violating_output_dir",
        ],
        rows,
    )


def write_deliverability_report_txt(path: Path, rows: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    lines.append("INCREMENTAL LOW-VOLTAGE DELIVERABILITY REPORT")
    lines.append("=" * 79)
    lines.append("")

    for row in rows:
        lines.append("POI bus: {}".format(row.get("poi_bus", "")))
        lines.append("Data-center bus: {}".format(row.get("new_bus", "")))
        lines.append(
            "Maximum MW deliverable without a low-voltage violation: {}"
            .format(row.get("maximum_deliverable_mw", ""))
        )
        lines.append(
            "First MW producing a low-voltage violation: {}"
            .format(row.get("first_low_voltage_violating_mw", ""))
        )
        lines.append(
            "Triggering contingency: {}"
            .format(row.get("triggering_contingency", ""))
        )
        lines.append(
            "Monitored element: BUS {} - {}"
            .format(
                row.get("monitored_bus_number", ""),
                row.get("monitored_bus_name", ""),
            )
        )
        lines.append(
            "Base kV: {}".format(row.get("monitored_bus_base_kv", ""))
        )
        lines.append(
            "Observed voltage: {} pu".format(row.get("voltage_pu", ""))
        )
        lines.append(
            "Low-voltage limit: {} pu"
            .format(row.get("low_voltage_limit_pu", ""))
        )
        lines.append(
            "Violation below limit: {} pu"
            .format(row.get("voltage_deviation_pu", ""))
        )
        lines.append(
            "Limiting reason: {}".format(row.get("limiting_reason", ""))
        )
        lines.append(
            "Detailed contingency output: {}"
            .format(row.get("first_violating_output_dir", ""))
        )
        lines.append("")
        lines.append("-" * 79)
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")



def _html_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return html.escape(str(value))
        return html.escape("{:.6f}".format(value).rstrip("0").rstrip("."))
    return html.escape(str(value))


def _html_number(value, decimals=1, default=0.0) -> float:
    try:
        if value in (None, ""):
            return float(default)
        return round(float(value), decimals)
    except (TypeError, ValueError):
        return float(default)


def _html_table(table_id: str, rows: List[dict], columns, empty_message: str) -> str:
    if not rows:
        return '<div class="empty">{}</div>'.format(html.escape(empty_message))
    header = "".join('<th>{}</th>'.format(html.escape(label)) for _, label in columns)
    body_rows = []
    for row in rows:
        cells = []
        for key, _ in columns:
            value = row.get(key, "")
            css_class = ""
            if key in ("result", "limiting_reason"):
                upper = str(value).upper()
                if upper == "PASS" or "WITHOUT_VIOLATION" in upper:
                    css_class = ' class="status pass"'
                elif upper:
                    css_class = ' class="status fail"'
            cells.append('<td{}>{}</td>'.format(css_class, _html_value(value)))
        body_rows.append("<tr>{}</tr>".format("".join(cells)))
    return ('<div class="table-wrap"><table id="{}"><thead><tr>{}</tr></thead>'
            '<tbody>{}</tbody></table></div>').format(
                html.escape(table_id), header, "".join(body_rows)
            )


def write_self_contained_html_report(
    path: Path,
    config: dict,
    deliverability_rows: List[dict],
    hosting_rows: List[dict],
    step_rows: List[dict],
    source_paths: dict,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    deliverability_columns = [
        ("poi_bus", "POI Bus"), ("new_bus", "Data-Center Bus"),
        ("maximum_deliverable_mw", "Maximum Deliverable MW"),
        ("first_low_voltage_violating_mw", "First Violating MW"),
        ("triggering_contingency", "Triggering Contingency"),
        ("monitored_bus_number", "Limiting Bus"), ("monitored_bus_name", "Bus Name"),
        ("monitored_bus_base_kv", "Base kV"), ("voltage_pu", "Observed Voltage (pu)"),
        ("low_voltage_limit_pu", "Limit (pu)"), ("voltage_deviation_pu", "Below Limit (pu)"),
        ("limiting_reason", "Limiting Reason"),
    ]
    hosting_columns = [
        ("poi_bus", "POI Bus"), ("starting_mw", "Starting MW"),
        ("requested_maximum_mw", "Requested Maximum MW"),
        ("increment_mw", "Increment MW"), ("maximum_deliverable_mw", "Maximum Deliverable MW"),
        ("first_violating_mw", "First Violating MW"),
        ("low_voltage_violation_count", "Low-V Count"),
        ("high_voltage_violation_count", "High-V Count"),
        ("flow_violation_count", "Flow Count"), ("failure_count", "Failure Count"),
        ("limiting_reason", "Limiting Reason"),
    ]
    step_columns = [
        ("poi_bus", "POI Bus"), ("new_bus", "Data-Center Bus"), ("step_number", "Step"),
        ("tested_mw", "Tested MW"), ("tested_mvar", "Tested Mvar"), ("result", "Result"),
        ("low_voltage_violation_count", "Low-V Count"),
        ("high_voltage_violation_count", "High-V Count"),
        ("flow_violation_count", "Flow Count"), ("failure_count", "Failure Count"),
    ]
    valid_max_values = [
        _html_number(r.get("maximum_deliverable_mw"))
        for r in deliverability_rows
        if str(r.get("maximum_deliverable_mw", "")).strip() != ""
    ]
    passed_steps = sum(1 for r in step_rows if str(r.get("result", "")).upper() == "PASS")
    low_limit = _html_number(config.get("low_voltage_limit", 0.92), 3, 0.92)
    increment = _html_number(config.get("load_increment_mw", 10.0), 2, 10.0)
    scale_candidates = list(valid_max_values)
    scale_candidates.extend(
        _html_number(r.get("first_low_voltage_violating_mw"))
        for r in deliverability_rows
        if str(r.get("first_low_voltage_violating_mw", "")).strip() != ""
    )
    scale_max = max(scale_candidates + [1.0])

    poi_capacity_cards = []
    chart_rows = []
    for row in deliverability_rows:
        raw_maximum = row.get("maximum_deliverable_mw", "")
        first_bad = row.get("first_low_voltage_violating_mw", "")
        has_confirmed_maximum = str(raw_maximum).strip() != ""
        value = _html_number(raw_maximum) if has_confirmed_maximum else 0.0
        width = min(100.0, 100.0 * value / scale_max)

        if has_confirmed_maximum:
            capacity_text = "{} MW".format(_html_value(raw_maximum))
            capacity_note = "Maximum passing tested capacity"
        elif str(first_bad).strip() != "":
            capacity_text = "Below {} MW".format(_html_value(first_bad))
            capacity_note = "Starting test failed; exact maximum not established"
        else:
            capacity_text = "Not determined"
            capacity_note = "No valid passing limit was established"

        poi_capacity_cards.append(
            '<div class="card poi-card"><span>POI {} Maximum Capacity</span>'
            '<strong>{}</strong><small>{}</small></div>'.format(
                _html_value(row.get("poi_bus", "")),
                capacity_text,
                html.escape(capacity_note),
            )
        )
        chart_rows.append(
            '<div class="bar-row"><div class="bar-label">POI {}</div>'
            '<div class="bar-track"><div class="bar-fill" style="width:{:.2f}%"></div></div>'
            '<div class="bar-value"><strong>{}</strong> MW<span>First limit: {}</span></div></div>'
            .format(_html_value(row.get("poi_bus", "")), width,
                    capacity_text,
                    _html_value(first_bad or "Not reached"))
        )
    source_items = "".join(
        '<li><strong>{}</strong><span>{}</span></li>'.format(
            html.escape(str(label)), html.escape(str(value)))
        for label, value in source_paths.items()
    )
    document = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Maximum MW Deliverability Report</title>
<style>
:root{--bg:#f4f7fb;--panel:#fff;--ink:#172033;--muted:#62708a;--line:#dce3ef;--accent:#2257d6;--accent2:#7c3aed;--good:#087f5b;--bad:#c92a2a;--shadow:0 10px 30px rgba(22,34,58,.08)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 Arial,Helvetica,sans-serif}.shell{max-width:1500px;margin:auto;padding:28px}.hero{padding:30px;border-radius:20px;background:linear-gradient(125deg,#15254a,#2257d6 60%,#7048e8);color:#fff;box-shadow:var(--shadow)}.eyebrow{font-size:12px;letter-spacing:.14em;text-transform:uppercase;opacity:.78}.hero h1{font-size:34px;line-height:1.1;margin:8px 0}.hero p{max-width:900px;margin:0;opacity:.9}.cards{display:grid;grid-template-columns:repeat(5,minmax(150px,1fr));gap:14px;margin:18px 0}.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow)}.card{padding:18px}.card span{display:block;color:var(--muted);font-size:12px;text-transform:uppercase}.card strong{display:block;font-size:25px;margin-top:6px}.card small{display:block;color:var(--muted);font-size:11px;margin-top:5px}.poi-card strong{font-size:22px}.panel{padding:20px;margin-top:18px}.panel-head{display:flex;align-items:center;justify-content:space-between;gap:15px;margin-bottom:14px}.panel h2{font-size:20px;margin:0}.panel p{color:var(--muted);margin:4px 0 0}.toolbar{display:flex;gap:10px;flex-wrap:wrap}.toolbar input,.toolbar select{border:1px solid var(--line);border-radius:10px;padding:9px 11px;background:#fff}.bar-row{display:grid;grid-template-columns:100px 1fr 170px;align-items:center;gap:14px;margin:13px 0}.bar-track{height:20px;border-radius:999px;background:#e8edf7;overflow:hidden}.bar-fill{height:100%;border-radius:999px;background:linear-gradient(90deg,var(--accent),var(--accent2))}.bar-value span{display:block;color:var(--muted);font-size:11px}.table-wrap{overflow:auto;border:1px solid var(--line);border-radius:12px;max-height:620px}table{width:100%;border-collapse:collapse;min-width:1050px}th,td{padding:10px 12px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}th{position:sticky;top:0;background:#edf2ff;z-index:1;font-size:12px;text-transform:uppercase}tbody tr:nth-child(even){background:#fafbfe}tbody tr:hover{background:#f0f4ff}.status{font-weight:700}.pass{color:var(--good)}.fail{color:var(--bad)}details{margin-top:18px}summary{cursor:pointer;font-weight:700;font-size:17px}.sources{list-style:none;padding:0}.sources li{padding:10px 0;border-bottom:1px solid var(--line)}.sources strong{display:block}.sources span{color:var(--muted);word-break:break-all}.empty{padding:24px;color:var(--muted);text-align:center}.footer{text-align:center;color:var(--muted);padding:25px 0 5px}@media(max-width:1000px){.cards{grid-template-columns:repeat(2,1fr)}.bar-row{grid-template-columns:80px 1fr}.bar-value{grid-column:2}}@media(max-width:600px){.shell{padding:12px}.cards{grid-template-columns:1fr}.hero h1{font-size:27px}}@media print{body{background:#fff}.shell{max-width:none;padding:0}.hero,.card,.panel{box-shadow:none}.toolbar{display:none}.table-wrap{max-height:none;overflow:visible}th{position:static}}
</style></head><body><main class="shell">
<section class="hero"><div class="eyebrow">PSS/E Incremental N-1 Study</div><h1>Maximum MW Deliverability Report</h1><p>Standalone offline report. Results, styles, filtering logic, and tables are embedded directly in this HTML file.</p></section>
<section class="cards">__POI_CAPACITY_CARDS__<div class="card"><span>POIs Studied</span><strong>__POI_COUNT__</strong></div><div class="card"><span>Tested Steps</span><strong>__STEP_COUNT__</strong></div><div class="card"><span>Passing Steps</span><strong>__PASSED_STEPS__</strong></div><div class="card"><span>Low-Voltage Limit</span><strong>__LOW_LIMIT__ pu</strong></div></section>
<section class="panel"><div class="panel-head"><div><h2>POI Deliverability Comparison</h2><p>Maximum tested MW that passed the low-voltage criterion. Increment: __INCREMENT__ MW.</p></div></div>__CHART__</section>
<section class="panel"><div class="panel-head"><div><h2>Maximum MW Deliverability</h2><p>The principal report, including the first limiting low-voltage result.</p></div><div class="toolbar"><input id="deliverabilitySearch" type="search" placeholder="Filter deliverability..."></div></div>__DELIVERABILITY_TABLE__</section>
<details class="panel" open><summary>Hosting-Capacity Summary</summary><div class="panel-head"><p>Counts and final result for each POI.</p><div class="toolbar"><input id="hostingSearch" type="search" placeholder="Filter summary..."></div></div>__HOSTING_TABLE__</details>
<details class="panel"><summary>All Incremental Test Steps</summary><div class="panel-head"><p>Every simulated MW step embedded in this file.</p><div class="toolbar"><input id="stepSearch" type="search" placeholder="Filter steps..."><select id="stepStatus"><option value="">All results</option><option value="PASS">Pass</option><option value="FAIL">Limiting/failed</option></select></div></div>__STEP_TABLE__</details>
<details class="panel"><summary>Run Configuration and Source Files</summary><ul class="sources">__SOURCES__</ul></details>
<div class="footer">Generated by the PSS/E incremental deliverability workflow. This page does not require external files to display its data.</div></main>
<script>
function bindFilter(inputId,tableId,statusId){const input=document.getElementById(inputId),table=document.getElementById(tableId),status=statusId?document.getElementById(statusId):null;if(!input||!table)return;function apply(){const q=input.value.toLowerCase().trim(),mode=status?status.value:"";for(const row of table.tBodies[0].rows){const t=row.innerText.toLowerCase();let v=!q||t.includes(q);if(mode==="PASS")v=v&&t.includes("pass");if(mode==="FAIL")v=v&&!t.includes("pass");row.hidden=!v;}}input.addEventListener("input",apply);if(status)status.addEventListener("change",apply)}
bindFilter("deliverabilitySearch","deliverabilityTable");bindFilter("hostingSearch","hostingTable");bindFilter("stepSearch","stepTable","stepStatus");
</script></body></html>'''
    replacements = {
        "__POI_COUNT__": str(len(deliverability_rows)),
        "__POI_CAPACITY_CARDS__": "".join(poi_capacity_cards),
        "__STEP_COUNT__": str(len(step_rows)),
        "__PASSED_STEPS__": str(passed_steps),
        "__LOW_LIMIT__": _html_value(low_limit),
        "__INCREMENT__": _html_value(increment),
        "__CHART__": "".join(chart_rows) or '<div class="empty">No deliverability results are available.</div>',
        "__DELIVERABILITY_TABLE__": _html_table("deliverabilityTable", deliverability_rows, deliverability_columns, "No deliverability rows are available."),
        "__HOSTING_TABLE__": _html_table("hostingTable", hosting_rows, hosting_columns, "No hosting-capacity rows are available."),
        "__STEP_TABLE__": _html_table("stepTable", step_rows, step_columns, "No incremental step rows are available."),
        "__SOURCES__": source_items,
    }
    for token, value in replacements.items():
        document = document.replace(token, value)
    path.write_text(document, encoding="utf-8")


# =============================================================================
# COMPLETE LOAD-THEN-CONTINGENCY WORKFLOW
# =============================================================================

def run_combined(config_path: Path) -> None:
    """
    Determine incremental low-voltage load-delivery capability at each POI.

    For every configured POI, the configured POI MW is treated as that POI's
    maximum requested test capacity. The study starts at load_increment_mw
    (normally 10 MW), creates a fresh modified SAV from the original case,
    runs the full N-1 analysis, and increases the load by load_increment_mw.
    The search stops at the first low-voltage violation, non-converged/failed
    case, or after the POI-specific maximum requested capacity is tested.
    """
    with config_path.open("r", encoding="utf-8") as stream:
        config = json.load(stream)

    psspy_module = initialize_psse(
        psse_bin=config.get("psse_bin"),
        max_buses=int(config.get("max_buses", 150000)),
    )

    try:
        psspy_module.multisection_reporting(1)
    except Exception:
        pass

    input_sav = select_base_case_file(config=config, config_path=config_path)
    base_output_sav = Path(config["output_sav"]).expanduser().resolve()
    base_report_json = Path(
        config.get("report_json", str(base_output_sav.with_suffix(".json")))
    ).expanduser().resolve()

    contingency_root = Path(
        config.get(
            "contingency_output_root",
            str(base_output_sav.parent / "Contingency_Results"),
        )
    ).expanduser().resolve()

    increment_mw = float(config.get("load_increment_mw", 10.0))
    if increment_mw <= 0.0:
        raise ValueError("load_increment_mw must be greater than zero.")

    maximum_test_mw = float(config.get("maximum_test_mw", 10000.0))
    if maximum_test_mw <= 0.0:
        raise ValueError("maximum_test_mw must be greater than zero.")

    summary_path = Path(
        config.get(
            "hosting_capacity_summary_csv",
            str(base_output_sav.parent / "hosting_capacity_summary.csv"),
        )
    ).expanduser().resolve()
    summary_path.parent.mkdir(parents=True, exist_ok=True)

    report_folder = Path(
        config.get(
            "deliverability_report_folder",
            str(base_output_sav.parent / "Report"),
        )
    ).expanduser().resolve()
    report_folder.mkdir(parents=True, exist_ok=True)
    deliverability_report_csv = report_folder / "maximum_mw_deliverability_report.csv"
    deliverability_report_txt = report_folder / "maximum_mw_deliverability_report.txt"
    deliverability_report_html = report_folder / "maximum_mw_deliverability_report.html"

    poi_loads = prepare_pois(config)
    hosting_rows: List[dict] = []
    deliverability_rows: List[dict] = []
    step_rows: List[dict] = []

    step_summary_path = summary_path.with_name(
        summary_path.stem + "_all_steps.csv"
    )

    print("\n" + "=" * 79)
    print("INCREMENTAL POI LOAD-DELIVERY / HOSTING-CAPACITY STUDY")
    print("=" * 79)
    print(
        "Each POI starts at {:.4f} MW and increases by {:.4f} MW."
        .format(increment_mw, increment_mw)
    )
    print(
        "The MW entered for each POI is its POI-specific maximum test capacity."
    )

    for base_poi in poi_loads:
        requested_maximum_mw = float(base_poi.mw)
        starting_mw = float(increment_mw)
        current_mw = float(increment_mw)

        if requested_maximum_mw <= 0.0:
            raise ValueError(
                "Configured maximum MW for POI {} must be greater than zero."
                .format(base_poi.poi_bus)
            )

        # The POI-specific input controls this POI's upper sweep limit.
        # maximum_test_mw remains only a global safety ceiling.
        poi_maximum_test_mw = min(requested_maximum_mw, maximum_test_mw)

        if poi_maximum_test_mw < starting_mw:
            raise ValueError(
                "POI {} maximum capacity ({:.4f} MW) is below the first "
                "test step ({:.4f} MW)."
                .format(
                    base_poi.poi_bus,
                    poi_maximum_test_mw,
                    starting_mw,
                )
            )
        last_acceptable_mw = None
        last_acceptable_sav = ""
        first_violating_mw = None
        first_violating_sav = ""
        first_violating_output_dir = ""
        limiting_reason = ""
        limiting_result = {
            "voltage_violation_count": 0,
            "low_voltage_violation_count": 0,
            "high_voltage_violation_count": 0,
            "flow_violation_count": 0,
            "failure_count": 0,
            "most_severe_low_voltage": {},
        }

        print("\n" + "-" * 79)
        print(
            "POI {} -> new bus {}; sweep {:.4f} MW to {:.4f} MW".format(
                base_poi.poi_bus,
                base_poi.new_bus,
                starting_mw,
                poi_maximum_test_mw,
            )
        )
        print("-" * 79)

        step_number = 1

        while current_mw <= poi_maximum_test_mw + 1.0e-9:
            print("\n[POI {} | STEP {}] Requested load = {:.4f} MW".format(
                base_poi.poi_bus, step_number, current_mw
            ))
            test_poi = PoiLoad(
                poi_bus=base_poi.poi_bus,
                new_bus=base_poi.new_bus,
                load_id=base_poi.load_id,
                mw=current_mw,
                power_factor=base_poi.power_factor,
                mvar=calculate_mvar(current_mw, base_poi.power_factor),
            )

            poi_output_sav = create_increment_output_path(
                base_path=base_output_sav,
                poi_bus=test_poi.poi_bus,
                new_bus=test_poi.new_bus,
                mw=current_mw,
                suffix=".sav",
            )
            poi_report_json = create_increment_output_path(
                base_path=base_report_json,
                poi_bus=test_poi.poi_bus,
                new_bus=test_poi.new_bus,
                mw=current_mw,
                suffix=".json",
            )

            print(
                "\nTesting POI {} at {:.4f} MW ({:.4f} Mvar)...".format(
                    test_poi.poi_bus, test_poi.mw, test_poi.mvar
                )
            )

            try:
                run_single_poi_study(
                    psspy=psspy_module,
                    input_sav=input_sav,
                    output_sav=poi_output_sav,
                    report_json=poi_report_json,
                    poi=test_poi,
                    config=config,
                )

                if not poi_output_sav.is_file():
                    raise RuntimeError(
                        "Modified SAV was not created: {}".format(poi_output_sav)
                    )

                mw_label = (
                    "{:.3f}".format(current_mw)
                    .rstrip("0")
                    .rstrip(".")
                    .replace(".", "p")
                )
                step_output_root = contingency_root / (
                    "POI_{}_BUS_{}".format(test_poi.poi_bus, test_poi.new_bus)
                ) / ("MW_{}".format(mw_label))

                result = run_contingency_analysis(
                    psspy_module=psspy_module,
                    case_file=poi_output_sav,
                    poi_bus=test_poi.poi_bus,
                    output_root=step_output_root,
                    config=config,
                )

            except Exception as error:
                first_violating_mw = current_mw
                first_violating_sav = str(poi_output_sav)
                limiting_reason = "LOAD_ADDITION_OR_ANALYSIS_FAILURE: {}".format(error)
                limiting_result = {
                    "voltage_violation_count": 0,
                    "low_voltage_violation_count": 0,
                    "high_voltage_violation_count": 0,
                    "flow_violation_count": 0,
                    "failure_count": 1,
                    "most_severe_low_voltage": {},
                }
                step_rows.append({
                    "poi_bus": test_poi.poi_bus,
                    "new_bus": test_poi.new_bus,
                    "step_number": step_number,
                    "tested_mw": current_mw,
                    "tested_mvar": test_poi.mvar,
                    "passed_low_voltage_criterion": False,
                    "low_voltage_violation_count": 0,
                    "high_voltage_violation_count": 0,
                    "flow_violation_count": 0,
                    "failure_count": 1,
                    "result": limiting_reason,
                    "sav_file": str(poi_output_sav),
                    "output_dir": "",
                })
                write_csv(str(step_summary_path), [
                    "poi_bus", "new_bus", "step_number", "tested_mw",
                    "tested_mvar", "passed_low_voltage_criterion",
                    "low_voltage_violation_count", "high_voltage_violation_count",
                    "flow_violation_count", "failure_count", "result",
                    "sav_file", "output_dir"
                ], step_rows)
                print(
                    "Stopping POI {} at {:.4f} MW: {}".format(
                        test_poi.poi_bus, current_mw, limiting_reason
                    )
                )
                break

            if result["acceptable_for_low_voltage"]:
                last_acceptable_mw = current_mw
                last_acceptable_sav = str(poi_output_sav)
                print(
                    "POI {} at {:.4f} MW passed the low-voltage criterion "
                    "(low-voltage violations = 0; high-voltage = {}; flow = {})."
                    .format(
                        test_poi.poi_bus,
                        current_mw,
                        result["high_voltage_violation_count"],
                        result["flow_violation_count"],
                    )
                )
                step_rows.append({
                    "poi_bus": test_poi.poi_bus,
                    "new_bus": test_poi.new_bus,
                    "step_number": step_number,
                    "tested_mw": current_mw,
                    "tested_mvar": test_poi.mvar,
                    "passed_low_voltage_criterion": True,
                    "low_voltage_violation_count": result["low_voltage_violation_count"],
                    "high_voltage_violation_count": result["high_voltage_violation_count"],
                    "flow_violation_count": result["flow_violation_count"],
                    "failure_count": result["failure_count"],
                    "result": "PASS",
                    "sav_file": str(poi_output_sav),
                    "output_dir": str(result["output_dir"]),
                })
                write_csv(str(step_summary_path), [
                    "poi_bus", "new_bus", "step_number", "tested_mw",
                    "tested_mvar", "passed_low_voltage_criterion",
                    "low_voltage_violation_count", "high_voltage_violation_count",
                    "flow_violation_count", "failure_count", "result",
                    "sav_file", "output_dir"
                ], step_rows)
                next_mw = current_mw + increment_mw
                print("Next test for POI {} = {:.4f} MW".format(
                    test_poi.poi_bus, next_mw
                ))
                current_mw = next_mw
                step_number += 1
                continue

            first_violating_mw = current_mw
            first_violating_sav = str(poi_output_sav)
            first_violating_output_dir = str(result["output_dir"])
            limiting_result = result

            reasons = []
            if result["has_low_voltage_violation"]:
                reasons.append("LOW_VOLTAGE_VIOLATION")
            if result["has_nonconvergence"]:
                reasons.append("NONCONVERGENCE_OR_FAILURE")
            limiting_reason = "+".join(reasons) or "UNKNOWN_LOW_VOLTAGE_LIMIT"

            step_rows.append({
                "poi_bus": test_poi.poi_bus,
                "new_bus": test_poi.new_bus,
                "step_number": step_number,
                "tested_mw": current_mw,
                "tested_mvar": test_poi.mvar,
                "passed_low_voltage_criterion": False,
                "low_voltage_violation_count": result["low_voltage_violation_count"],
                "high_voltage_violation_count": result["high_voltage_violation_count"],
                "flow_violation_count": result["flow_violation_count"],
                "failure_count": result["failure_count"],
                "result": limiting_reason,
                "sav_file": str(poi_output_sav),
                "output_dir": str(result["output_dir"]),
            })
            write_csv(str(step_summary_path), [
                "poi_bus", "new_bus", "step_number", "tested_mw",
                "tested_mvar", "passed_low_voltage_criterion",
                "low_voltage_violation_count", "high_voltage_violation_count",
                "flow_violation_count", "failure_count", "result",
                "sav_file", "output_dir"
            ], step_rows)
            print(
                "First limiting result for POI {} occurred at {:.4f} MW: {}"
                .format(test_poi.poi_bus, current_mw, limiting_reason)
            )
            break

        if first_violating_mw is None:
            limiting_reason = "POI_MAXIMUM_CAPACITY_REACHED_WITHOUT_VIOLATION"

        limiting_voltage = limiting_result.get("most_severe_low_voltage", {}) or {}
        triggering_contingency = limiting_voltage.get("contingency", "")
        monitored_bus_number = limiting_voltage.get("bus_number", "")
        monitored_bus_name = limiting_voltage.get("bus_name", "")
        monitored_bus_base_kv = limiting_voltage.get("base_kv", "")
        minimum_voltage_pu = limiting_voltage.get("voltage_pu", "")
        low_voltage_limit_pu = limiting_voltage.get(
            "limit_pu", config.get("low_voltage_limit", 0.92)
        )
        voltage_deviation_pu = limiting_voltage.get(
            "deviation_from_limit_pu", ""
        )

        hosting_rows.append({
            "poi_bus": base_poi.poi_bus,
            "new_bus": base_poi.new_bus,
            "starting_mw": starting_mw,
            "requested_maximum_mw": requested_maximum_mw,
            "increment_mw": increment_mw,
            "maximum_deliverable_mw": (
                last_acceptable_mw if last_acceptable_mw is not None else ""
            ),
            "first_violating_mw": (
                first_violating_mw if first_violating_mw is not None else ""
            ),
            "limiting_reason": limiting_reason,
            "triggering_contingency": triggering_contingency,
            "monitored_bus_number": monitored_bus_number,
            "monitored_bus_name": monitored_bus_name,
            "monitored_bus_base_kv": monitored_bus_base_kv,
            "minimum_voltage_pu": minimum_voltage_pu,
            "low_voltage_limit_pu": low_voltage_limit_pu,
            "voltage_deviation_pu": voltage_deviation_pu,
            "voltage_violation_count": limiting_result.get(
                "voltage_violation_count", 0
            ),
            "low_voltage_violation_count": limiting_result.get(
                "low_voltage_violation_count", 0
            ),
            "high_voltage_violation_count": limiting_result.get(
                "high_voltage_violation_count", 0
            ),
            "flow_violation_count": limiting_result.get(
                "flow_violation_count", 0
            ),
            "failure_count": limiting_result.get("failure_count", 0),
            "last_acceptable_sav": last_acceptable_sav,
            "first_violating_sav": first_violating_sav,
            "first_violating_output_dir": first_violating_output_dir,
        })

        deliverability_rows.append({
            "poi_bus": base_poi.poi_bus,
            "new_bus": base_poi.new_bus,
            "maximum_deliverable_mw": (
                last_acceptable_mw if last_acceptable_mw is not None else ""
            ),
            "first_low_voltage_violating_mw": (
                first_violating_mw if first_violating_mw is not None else ""
            ),
            "triggering_contingency": triggering_contingency,
            "monitored_element_type": (
                "BUS" if monitored_bus_number != "" else ""
            ),
            "monitored_bus_number": monitored_bus_number,
            "monitored_bus_name": monitored_bus_name,
            "monitored_bus_base_kv": monitored_bus_base_kv,
            "voltage_pu": minimum_voltage_pu,
            "low_voltage_limit_pu": low_voltage_limit_pu,
            "voltage_deviation_pu": voltage_deviation_pu,
            "limiting_reason": limiting_reason,
            "first_violating_output_dir": first_violating_output_dir,
        })

        # Rewrite after every POI so completed results survive a later failure.
        write_hosting_capacity_summary(summary_path, hosting_rows)
        write_deliverability_report_csv(
            deliverability_report_csv, deliverability_rows
        )
        write_deliverability_report_txt(
            deliverability_report_txt, deliverability_rows
        )
        write_self_contained_html_report(
            deliverability_report_html,
            config,
            deliverability_rows,
            hosting_rows,
            step_rows,
            {
                "Base SAV": input_sav,
                "Hosting summary CSV": summary_path,
                "All-steps CSV": step_summary_path,
                "Deliverability CSV": deliverability_report_csv,
                "Deliverability TXT": deliverability_report_txt,
                "Contingency output root": contingency_root,
            },
        )

    print("\n" + "=" * 79)
    print("INCREMENTAL POI STUDY COMPLETED")
    print("=" * 79)
    print("Hosting-capacity summary: {}".format(summary_path))
    print("All tested MW steps: {}".format(step_summary_path))
    print("Deliverability report CSV: {}".format(deliverability_report_csv))
    print("Deliverability report TXT: {}".format(deliverability_report_txt))
    print("Self-contained HTML report: {}".format(deliverability_report_html))

    for row in hosting_rows:
        print(
            "POI {}: maximum deliverable MW={}, first limiting MW={}, reason={}"
            .format(
                row["poi_bus"],
                row["maximum_deliverable_mw"],
                row["first_violating_mw"],
                row["limiting_reason"],
            )
        )

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Increase each configured POI load by fixed MW steps and determine "
            "the last MW with no low-voltage violation."
        )
    )
    parser.add_argument(
        "config", nargs="?", type=Path, default=None,
        help="JSON configuration path; defaults to config_example.json beside this script.",
    )
    args, unknown_args = parser.parse_known_args()
    if unknown_args:
        print("Ignoring IDE-supplied command-line arguments: {}".format(unknown_args))

    script_directory = Path(__file__).resolve().parent
    config_path = (
        args.config.expanduser().resolve()
        if args.config
        else script_directory / "incremental_low_voltage_config.json"
    )
    if config_path.is_dir():
        config_path = config_path / "incremental_low_voltage_config.json"
    if not config_path.is_file():
        raise FileNotFoundError("Configuration file not found: {}".format(config_path))

    print("Using configuration file: {}".format(config_path))

    # Collect the POI bus numbers and capacities, write them into the JSON,
    # and then launch the existing PSS/E workflow using the updated file.
    collect_poi_inputs_and_update_json(config_path)
    run_combined(config_path)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("\nWorkflow terminated with an error:")
        traceback.print_exc()
        raise