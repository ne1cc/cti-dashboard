"""Dashboard presets (#148): scope by registry condition node, add one by YAML alone.

Reads the session two-profile fixture warehouse. Readers are checked against the
#146 mart baseline (exact ids and counts, 1e-6 relative on rates), so a preset that
drops or adds a row relative to the profile-scoped marts fails here.
"""

import hashlib
import json
import shutil
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest
import yaml

from src.presets import Preset, load_presets, preset_from_profile, registry_condition_key
from src.profiles import ProfileRegistry
from tests.mart_baseline import cells_match, load_baseline
from tests.preset_helpers import preset_for

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(ROOT / "dashboard"))

PRESET_IDS = ("adrd", "oncology_nsclc")
# reader name -> baseline mart it must reproduce (all `select *` of that mart).
BASELINE_READERS = {
    "priority_queue": "mart_feasibility_priority_queue",
    "recruiting_competition": "mart_recruiting_competition",
    "condition_geography_trends": "mart_condition_geography_trends",
    "site_overlap": "mart_site_overlap",
    "data_reliability": "mart_data_reliability",
}


@pytest.fixture(autouse=True)
def _readers_on_fixture_warehouse(
    registry_preset_project_root: Path, monkeypatch: pytest.MonkeyPatch
):
    import streamlit as st

    from src.config import get_config
    from src.profiles import get_registry

    shared_path = registry_preset_project_root / "config/profiles/shared_preset.yml"
    shared_profile = yaml.safe_load((ROOT / "config/profiles/adrd.yml").read_text())
    shared_profile["profile"].update(id="shared_preset", display_name="Shared Preset")
    shared_path.write_text(yaml.safe_dump(shared_profile), encoding="utf-8")
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(registry_preset_project_root))
    get_config.cache_clear()
    get_registry.cache_clear()
    monkeypatch.chdir(registry_preset_project_root)
    st.cache_data.clear()
    st.cache_resource.clear()
    _data().query.clear()
    get_config.cache_clear()
    get_registry.cache_clear()
    yield
    st.cache_data.clear()
    st.cache_resource.clear()
    _data().query.clear()
    get_config.cache_clear()
    get_registry.cache_clear()


def _data():
    from components import data

    return data


def _clear_reader_caches() -> None:
    import streamlit as st

    from src.config import get_config
    from src.profiles import get_registry

    st.cache_data.clear()
    st.cache_resource.clear()
    _data().query.clear()
    get_config.cache_clear()
    get_registry.cache_clear()


@pytest.fixture(scope="module")
def registry_baseline_roots(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Build one canonical registry warehouse per profile's unchanged #146 source run."""
    from dataclasses import replace

    from tests.fixture_warehouse import base_adrd_run, base_nsclc_run, build_fixture_warehouse

    mesh_by_preset = {
        "adrd": {"id": "D000544", "term": "Alzheimer Disease"},
        "oncology_nsclc": {
            "id": "D002289",
            "term": "Carcinoma, Non-Small-Cell Lung",
        },
    }
    roots = {}
    for preset_id in PRESET_IDS:
        base = base_adrd_run() if preset_id == "adrd" else base_nsclc_run()
        mesh = {"conditionBrowseModule": {"meshes": [mesh_by_preset[preset_id]]}}
        run = replace(
            base,
            profile="full_catalog",
            condition="",
            study_overrides={f"NCT{i:08d}": {"derivedSection": mesh} for i in range(1, 11)},
        )
        root = tmp_path_factory.mktemp(f"reader_baseline_{preset_id}")
        build_fixture_warehouse(root, runs=[run])
        roots[preset_id] = root
    return roots


def _cell(value, sample):
    """A reader cell in the baseline's JSON form.

    `sample` is a non-null baseline value of the same column. pandas turns an int
    column holding a NULL into floats and dates into Timestamps; undo only that.
    """
    if value is None or (not isinstance(value, str | list) and pd.isna(value)):
        return None
    if hasattr(value, "item") and not isinstance(value, pd.Timestamp):
        value = value.item()
    if isinstance(value, pd.Timestamp):
        text = str(value)
        return text[:10] if isinstance(sample, str) and len(sample) == 10 else text
    if isinstance(value, float) and isinstance(sample, int) and value.is_integer():
        return int(value)
    return value if isinstance(value, bool | int | float | str) else str(value)


def test_registry_condition_key_matches_preset_mapping(registry_preset_project_root: Path) -> None:
    """Every mapped YAML node hash is the value exposed by its preset."""
    data = _data()
    dim = data.query(
        "select distinct preset_id, condition_group "
        "from main_intermediate.int_registry_preset_condition_mapping"
    )
    assert not dim.empty
    for row in dim.itertuples():
        node_id = f"group:{row.condition_group}"
        key = registry_condition_key(node_id)
        assert node_id in preset_for(row.preset_id).node_ids
        assert key in preset_for(row.preset_id).registry_condition_keys


@pytest.mark.parametrize("preset_id", PRESET_IDS)
@pytest.mark.parametrize("reader", sorted(BASELINE_READERS))
def test_preset_results_equal_the_146_baseline(
    preset_id: str,
    reader: str,
    registry_baseline_roots: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.config import get_config
    from src.profiles import get_registry

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(registry_baseline_roots[preset_id]))
    monkeypatch.chdir(registry_baseline_roots[preset_id])
    get_config.cache_clear()
    get_registry.cache_clear()
    import streamlit as st

    st.cache_data.clear()
    st.cache_resource.clear()
    _data()._connection.clear()
    _data().query.clear()
    baseline = load_baseline()[BASELINE_READERS[reader]]
    columns = baseline["columns"]
    profile_col = columns.index("indication_profile_id")
    compare_cols = [(i, c) for i, c in enumerate(columns) if c != "indication_profile_id"]
    expected = sorted(
        ([r[i] for i, _ in compare_cols] for r in baseline["rows"] if r[profile_col] == preset_id),
        key=lambda r: json.dumps(r, sort_keys=True),
    )
    assert expected, f"{reader}: the baseline holds no {preset_id} rows to compare"
    frame = getattr(_data(), reader)(preset_for(preset_id))
    samples = [
        next((r[pos] for r in expected if r[pos] is not None), None)
        for pos in range(len(compare_cols))
    ]
    got = sorted(
        (
            [_cell(row[c], samples[pos]) for pos, (_, c) in enumerate(compare_cols)]
            for row in frame.astype(object).to_dict("records")
        ),
        key=lambda r: json.dumps(r, sort_keys=True),
    )
    assert len(got) == len(expected), f"{reader}({preset_id}): {len(got)} rows != {len(expected)}"
    for want, have in zip(expected, got, strict=True):
        assert all(cells_match(w, h) for w, h in zip(want, have, strict=True)), (
            f"{reader}({preset_id}): {want} != {have}"
        )


def test_trial_explorer_equals_baseline_trials(
    registry_baseline_roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.config import get_config
    from src.profiles import get_registry

    """Trial grain: the bridge join returns exactly the profile's baseline `dim_trial` rows."""
    baseline = load_baseline()["dim_trial"]
    cols = baseline["columns"]
    for preset_id in PRESET_IDS:
        monkeypatch.setenv("CTI_PROJECT_ROOT", str(registry_baseline_roots[preset_id]))
        monkeypatch.chdir(registry_baseline_roots[preset_id])
        get_config.cache_clear()
        get_registry.cache_clear()
        import streamlit as st

        st.cache_data.clear()
        st.cache_resource.clear()
        _data()._connection.clear()
        _data().query.clear()
        want = {
            r[cols.index("nct_id")]
            for r in baseline["rows"]
            if r[cols.index("indication_profile_id")] == preset_id
        }
        got = set(_data().trial_explorer(preset_for(preset_id))["nct_id"])
        assert got == want
        assert _data().preset_trial_count(preset_for(preset_id)) == len(want)


# --- adding a preset is one YAML file ---------------------------------------------


def _write_profile(directory: Path, profile_id: str, taxonomy: str) -> None:
    """A new preset = a copy of a shipped profile YAML with its own id, name, taxonomy."""
    raw = yaml.safe_load((ROOT / "config/profiles/adrd.yml").read_text())
    raw["profile"].update(
        {"id": profile_id, "display_name": "Throwaway Preset", "taxonomy": taxonomy}
    )
    (directory / f"{profile_id}.yml").write_text(yaml.safe_dump(raw))


def _registry(directory: Path) -> ProfileRegistry:
    return ProfileRegistry(profiles_dir=directory)


@pytest.fixture
def warehouse_copy(
    registry_baseline_roots: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A private copy of the fixture warehouse the test may write to; readers point at it."""
    import streamlit as st

    from src.config import get_config

    root = tmp_path / "root"
    shutil.copytree(registry_baseline_roots["adrd"], root)
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(root))
    get_config.cache_clear()
    st.cache_data.clear()
    st.cache_resource.clear()
    return root / "data/warehouse/clinical_trials.duckdb"


@pytest.fixture
def warehouse_with_second_adrd(warehouse_copy: Path) -> Path:
    """`throwaway_adrd` is a refreshed profile reusing the ADRD taxonomy.

    Registry trial identity stays fixed while preset memberships and preset mart rows
    are copied under the new YAML id. This models a preset after a refresh.
    """
    with duckdb.connect(str(warehouse_copy)) as con:
        tables = con.execute(
            "select c.table_schema, c.table_name from information_schema.columns c "
            "join information_schema.tables t using (table_schema, table_name) "
            "where c.column_name = 'preset_id' and t.table_type = 'BASE TABLE' "
            "and c.table_schema in ('main_marts', 'main_intermediate')"
        ).fetchall()
        for schema, table in tables:
            con.execute(
                f"insert into {schema}.{table} select * replace "
                "('throwaway_adrd' as preset_id) "
                "from "
                f"{schema}.{table} where preset_id = 'adrd'"
            )
    return warehouse_copy


PROFILE_FRAME_READERS = (
    "priority_queue",
    "recruiting_competition",
    "condition_geography_trends",
    "access_rates",
    "participation_prevalence",
    "site_overlap",
    "sponsor_landscape",
    "trial_explorer",
    "data_reliability",
    "early_stop_transparency",
    "results_posting_transparency",
)


def _adrd_baseline_trials() -> int:
    baseline = load_baseline()["dim_trial"]
    pid = baseline["columns"].index("indication_profile_id")
    return sum(1 for r in baseline["rows"] if r[pid] == "adrd")


def _assert_reads_only(preset: Preset) -> None:
    """Every reader returns this preset's profile alone, and no trial twice."""
    data = _data()
    for reader in PROFILE_FRAME_READERS:
        frame = getattr(data, reader)(preset)
        if "indication_profile_id" in frame.columns:
            if "preset_id" in frame.columns:
                assert set(frame["preset_id"]) <= {preset.preset_id}, reader
    explorer = data.trial_explorer(preset)
    assert explorer["nct_id"].is_unique
    assert len(explorer) == data.preset_trial_count(preset) == _adrd_baseline_trials()
    assert int(data.overview_metrics(preset)["total_trials"]) == len(explorer)


def test_a_throwaway_preset_needs_only_a_yaml_file(
    tmp_path: Path, warehouse_with_second_adrd: Path
) -> None:
    """A YAML nobody wired into code or dbt, once refreshed, reads its own rows.

    The preset reuses the shipped ADRD taxonomy, so `dim_condition` now holds the same
    node keys under `adrd` and `throwaway_adrd`. Each preset must read only its own
    profile: the ADRD figures may not grow, and the new preset must not read ADRD's.
    """
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    _write_profile(profiles, "throwaway_adrd", "config/condition_taxonomy.yml")
    [throwaway] = load_presets(_registry(profiles))
    assert (throwaway.preset_id, throwaway.name) == ("throwaway_adrd", "Throwaway Preset")
    assert throwaway.registry_condition_keys == preset_for("adrd").registry_condition_keys

    data = _data()
    # Both profiles are really in the warehouse, or the checks below prove nothing.
    profiles_present = set(
        data.query("select distinct preset_id from main_marts.bridge_preset_trial")["preset_id"]
    )
    assert {"adrd", "throwaway_adrd"} <= profiles_present
    _assert_reads_only(preset_for("adrd"))
    _assert_reads_only(throwaway)
    assert set(data.data_reliability(throwaway)["preset_id"]) == {"throwaway_adrd"}
    assert len(data.priority_queue(throwaway)) == len(data.priority_queue(preset_for("adrd")))


def test_shared_trials_keep_one_registry_identity_across_presets(
    shared_trial_project_root: Path,
) -> None:
    """Independent transforms must produce the NCT hash for both non-null keys.

    - Fails on missing profile rows, NULL keys or a profile-dependent dbt hash.
    - Synthetic snapshots test identity only, not live-registry selection parity.
    """
    # 1. Read actual dbt output rather than the copied-row reader-isolation fixture.
    warehouse = shared_trial_project_root / "data/warehouse/clinical_trials.duckdb"
    with duckdb.connect(str(warehouse), read_only=True) as con:
        rows = con.execute(
            "select nct_id, indication_profile_id, registry_trial_key, trial_key "
            "from main_marts.dim_trial order by nct_id, indication_profile_id"
        ).fetchall()
    assert {nct_id for nct_id, *_ in rows} == {f"NCT{i:08d}" for i in range(1, 11)}
    # 2. Check each row explicitly: count(distinct) alone silently ignores NULL.
    for nct_id in sorted({row[0] for row in rows}):
        shared = [row for row in rows if row[0] == nct_id]
        assert len(shared) == 2
        assert {row[1] for row in shared} == {"adrd", "oncology_nsclc"}
        expected = hashlib.md5(nct_id.encode()).hexdigest()
        assert [row[2] for row in shared] == [expected, expected]
        assert len({row[3] for row in shared}) == 2


def test_bridge_preset_trial_membership_and_scopes(
    registry_preset_project_root: Path,
) -> None:
    """Preset membership counts each trial once per preset and once in the registry union.

    Tests shared-node, no-MeSH, and snapshot currency across authoritative full_catalog runs.
    """
    warehouse = registry_preset_project_root / "data/warehouse/clinical_trials.duckdb"
    with duckdb.connect(str(warehouse), read_only=True) as con:
        # 1. Snapshot currency case:
        # In shared_trial_runs(full_catalog=True), all 10 trials run through 2026-09-15.
        # Verify current_record_flag selects the latest authoritative snapshot_date per trial
        # and marks earlier runs false.
        nct1_current_dates = set(
            con.execute(
                "select distinct strftime(snapshot_date, '%Y-%m-%d') "
                "from main_marts.bridge_preset_trial "
                "where nct_id = 'NCT00000001' and current_record_flag = true"
            ).fetchall()
        )
        assert nct1_current_dates == {("2026-09-15",)}

        nct1_stale_dates = set(
            con.execute(
                "select distinct strftime(snapshot_date, '%Y-%m-%d') "
                "from main_marts.bridge_preset_trial "
                "where nct_id = 'NCT00000001' and current_record_flag = false"
            ).fetchall()
        )
        assert nct1_stale_dates == {("2026-09-01",), ("2026-09-08",)}

        # 2. Shared-node case: one MeSH node ('Alzheimer Disease', D000544) shared
        # by two trials (NCT00000001, NCT00000002) and by two presets (adrd, shared_preset).
        shared_trials = con.execute(
            "select preset_id, nct_id, is_unassigned, membership_scope "
            "from main_marts.bridge_preset_trial "
            "where nct_id in ('NCT00000001', 'NCT00000002') and current_record_flag = true "
            "order by nct_id, preset_id"
        ).fetchall()
        assert [(r[0], r[1], r[2], r[3]) for r in shared_trials] == [
            ("adrd", "NCT00000001", False, "preset"),
            ("shared_preset", "NCT00000001", False, "preset"),
            ("adrd", "NCT00000002", False, "preset"),
            ("shared_preset", "NCT00000002", False, "preset"),
        ]

        # 3. No-MeSH / unmapped case: NCT00000010
        # NCT00000010 deliberately has no condition/MeSH.
        # It must NOT be in adrd or oncology_nsclc, but MUST be in unassigned.
        unmapped_preset_rows = con.execute(
            "select preset_id, nct_id, is_unassigned, membership_scope "
            "from main_marts.bridge_preset_trial "
            "where nct_id = 'NCT00000010' and current_record_flag = true"
        ).fetchall()
        assert len(unmapped_preset_rows) == 1
        assert unmapped_preset_rows[0] == ("unassigned", "NCT00000010", True, "unassigned")

        # 4. Each trial counted once per preset:
        # Check uniqueness of (preset_id, nct_id) among current records
        dup_check = con.execute(
            "select preset_id, nct_id, count(*) as c "
            "from main_marts.bridge_preset_trial "
            "where current_record_flag = true "
            "group by preset_id, nct_id having count(*) > 1"
        ).fetchall()
        assert not dup_check

        # 5. Registry union: each trial counted once in registry union
        # dim_registry_trial has exactly one row per NCT ID (all 10 trials NCT00000001..NCT00000010)
        reg_trials = con.execute(
            "select nct_id, registry_trial_key from main_marts.dim_registry_trial"
        ).fetchall()
        assert len(reg_trials) == 10
        assert {r[0] for r in reg_trials} == {f"NCT{i:08d}" for i in range(1, 11)}

        # And union of distinct NCT IDs across bridge_preset_trial equals dim_registry_trial
        bridge_union_trials = set(
            con.execute(
                "select distinct nct_id from main_marts.bridge_preset_trial "
                "where current_record_flag = true"
            ).fetchall()
        )
        assert bridge_union_trials == {(r[0],) for r in reg_trials}

        # 6. Check bridge_registry_trial_condition and dim_registry_condition:
        # NCT00000001 links to condition nodes (D000544 and ancestor D001523)
        nct1_conditions = con.execute(
            "select b.node_id, d.mapping_source, d.condition_display_name "
            "from main_marts.bridge_registry_trial_condition b "
            "join main_marts.dim_registry_condition d "
            "  on b.registry_condition_key = d.registry_condition_key "
            "where b.nct_id = 'NCT00000001'"
        ).fetchall()
        assert any("D000544" in r[0] for r in nct1_conditions)
        # NCT00000010 has no conditions in bridge
        assert (
            con.execute(
                "select count(*) from main_marts.bridge_registry_trial_condition "
                "where nct_id = 'NCT00000010'"
            ).fetchone()[0]
            == 0
        )


def test_newer_profile_only_pull_does_not_shift_registry_currency(
    registry_preset_project_root: Path,
) -> None:
    """A newer profile-only pull (e.g. adrd on 2026-09-22) must not shift global_max_snapshot
    or alter active_in_latest_snapshot_flag / current_record_flag in canonical registry marts.
    """
    import os

    warehouse = registry_preset_project_root / "data/warehouse/clinical_trials.duckdb"
    start = Path.cwd()
    try:
        os.chdir(registry_preset_project_root)
        with duckdb.connect(str(warehouse), read_only=True) as con:
            # Verify the 2026-09-22 profile-only run exists in stg_registry_trial_snapshots
            profile_pull = con.execute(
                "select profile, strftime(snapshot_date, '%Y-%m-%d') "
                "from main_staging.stg_registry_trial_snapshots "
                "where ingestion_run_id = '20260922T100000Z_profile_only'"
            ).fetchone()
            assert profile_pull == ("adrd", "2026-09-22")

            # Profile-only trial NCT00000095 is excluded from canonical registry marts
            assert (
                con.execute(
                    "select count(*) from main_marts.dim_registry_trial "
                    "where nct_id = 'NCT00000095'"
                ).fetchone()[0]
                == 0
            )
            assert (
                con.execute(
                    "select count(*) from main_marts.bridge_preset_trial "
                    "where nct_id = 'NCT00000095'"
                ).fetchone()[0]
                == 0
            )

            # NCT00000001 keeps its 2026-09-15 full_catalog state (COMPLETED, not TERMINATED),
            # and all 10 full_catalog trials remain active_in_latest_snapshot_flag = true.
            nct1_row = con.execute(
                "select current_overall_status, strftime(latest_seen_snapshot_date, '%Y-%m-%d'), "
                "active_in_latest_snapshot_flag, snapshot_id "
                "from main_marts.dim_registry_trial where nct_id = 'NCT00000001'"
            ).fetchone()
            assert nct1_row == ("COMPLETED", "2026-09-15", True, "20260915T100000Z_shared2")

            inactive_count = con.execute(
                "select count(*) from main_marts.dim_registry_trial "
                "where not active_in_latest_snapshot_flag"
            ).fetchone()[0]
            assert inactive_count == 0
    finally:
        os.chdir(start)


def test_bridge_preset_trial_distinct_snapshots(tmp_path: Path) -> None:
    """Distinct-snapshot and incremental carry-forward cases in canonical registry marts."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from tests.fixture_warehouse import (
        AddedStudy,
        base_adrd_run,
        build_dbt_fixture,
        prepare_fixture_root,
    )

    mesh = {
        "conditionBrowseModule": {
            "meshes": [{"id": "D000544", "term": "Alzheimer Disease"}],
        }
    }
    base_catalog = replace(base_adrd_run(), profile="full_catalog", condition="")
    # Run 1 (2026-09-01, full snapshot): includes NCT00000088 and NCT00000002 with MeSH D000544
    run1 = replace(
        base_catalog,
        started_at=datetime(2026, 9, 1, 10, tzinfo=UTC),
        run_id="20260901T100000Z_run1",
        added=(
            AddedStudy(
                nct_id="NCT00000088",
                clone_of="NCT00000001",
                overall_status="RECRUITING",
                condition="Alzheimer Disease",
            ),
        ),
        study_overrides={
            "NCT00000002": {"derivedSection": mesh},
            "NCT00000088": {"derivedSection": mesh},
        },
    )
    # Run 2 (2026-09-08, full snapshot): NCT00000088 absent; NCT00000002 observed directly
    run2 = replace(
        base_catalog,
        started_at=datetime(2026, 9, 8, 10, tzinfo=UTC),
        run_id="20260908T100000Z_run2",
        study_overrides={"NCT00000002": {"derivedSection": mesh}},
    )
    # Run 3 (2026-09-15, incremental delta): NCT00000002 omitted from delta page and
    # carried forward from run2 with snapshot_id=run3 and ingestion_run_id=run2.
    run3 = replace(
        base_catalog,
        started_at=datetime(2026, 9, 15, 10, tzinfo=UTC),
        run_id="20260915T100000Z_run3",
        updated_since="2026-09-08T00:00:00Z",
        study_overrides={"NCT00000002": None},
    )
    root = tmp_path / "distinct_snapshots_root"
    prepare_fixture_root(root, runs=[run1, run2, run3])
    # Run1 drops NCT00000088 before run2; exclude only the legacy fct_trial_snapshot
    # non-dropout guard while keeping all canonical registry & preset integrity tests active.
    build_dbt_fixture(root, exclude=("assert_one_current_record_per_trial",))

    warehouse = root / "data/warehouse/clinical_trials.duckdb"
    with duckdb.connect(str(warehouse), read_only=True) as con:
        # 1. NCT00000088 only exists on 2026-09-01: its current record in bridge_preset_trial
        # is on 2026-09-01, while active_in_latest_snapshot_flag in dim_registry_trial is False.
        nct88_current = con.execute(
            "select distinct strftime(snapshot_date, '%Y-%m-%d') "
            "from main_marts.bridge_preset_trial "
            "where nct_id = 'NCT00000088' and current_record_flag = true"
        ).fetchall()
        assert nct88_current == [("2026-09-01",)]

        nct88_dim = con.execute(
            "select strftime(latest_seen_snapshot_date, '%Y-%m-%d'), "
            "active_in_latest_snapshot_flag, snapshot_id, ingestion_run_id "
            "from main_marts.dim_registry_trial where nct_id = 'NCT00000088'"
        ).fetchone()
        assert nct88_dim == (
            "2026-09-01",
            False,
            "20260901T100000Z_run1",
            "20260901T100000Z_run1",
        )

        # 2. Carried-forward trial NCT00000002: carried into run3 (2026-09-15) while retaining
        # original observation provenance ingestion_run_id = run2 (2026-09-08).
        nct2_dim = con.execute(
            "select strftime(first_seen_snapshot_date, '%Y-%m-%d'), "
            "strftime(latest_seen_snapshot_date, '%Y-%m-%d'), "
            "active_in_latest_snapshot_flag, has_derived_mesh, snapshot_id, ingestion_run_id "
            "from main_marts.dim_registry_trial where nct_id = 'NCT00000002'"
        ).fetchone()
        assert nct2_dim == (
            "2026-09-01",
            "2026-09-15",
            True,
            True,
            "20260915T100000Z_run3",
            "20260908T100000Z_run2",
        )

        # Carried-forward MeSH rows join via snapshot_id in bridge_registry_trial_condition
        nct2_cond = con.execute(
            "select node_id, condition_group from main_marts.bridge_registry_trial_condition "
            "where nct_id = 'NCT00000002'"
        ).fetchall()
        assert nct2_cond == [("D000544", "Alzheimer Disease")]

        # Carried-forward row in bridge_preset_trial is current on 2026-09-15
        nct2_bridge = con.execute(
            "select preset_id, strftime(snapshot_date, '%Y-%m-%d'), "
            "snapshot_id, ingestion_run_id, current_record_flag "
            "from main_marts.bridge_preset_trial "
            "where nct_id = 'NCT00000002' order by snapshot_date"
        ).fetchall()
        assert nct2_bridge == [
            ("adrd", "2026-09-01", "20260901T100000Z_run1", "20260901T100000Z_run1", False),
            ("adrd", "2026-09-08", "20260908T100000Z_run2", "20260908T100000Z_run2", False),
            ("adrd", "2026-09-15", "20260915T100000Z_run3", "20260908T100000Z_run2", True),
        ]


def test_a_narrower_preset_reads_a_subset_of_the_nodes(
    tmp_path: Path, warehouse_with_second_adrd: Path
) -> None:
    """Keeping one group of the ADRD taxonomy narrows trial- and condition-grain readers."""
    taxonomy = yaml.safe_load((ROOT / "config/condition_taxonomy.yml").read_text())
    wanted = "alzheimers_disease"
    taxonomy["groups"] = [g for g in taxonomy["groups"] if g["condition_group"] == wanted]
    taxonomy_path = tmp_path / "taxonomy_only_alzheimers.yml"
    taxonomy_path.write_text(yaml.safe_dump(taxonomy))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    _write_profile(profiles, "throwaway_adrd", str(taxonomy_path))
    [narrow] = load_presets(_registry(profiles))
    assert narrow.node_ids == (f"group:{wanted}", f"group:{taxonomy['default']['condition_group']}")

    kept = {wanted, taxonomy["default"]["condition_group"]}
    data = _data()
    full_queue = data.priority_queue(preset_for("adrd"))
    queue = data.priority_queue(narrow)
    assert set(queue["condition_group"]) <= kept
    assert len(queue) == int(full_queue["condition_group"].isin(kept).sum()) > 0
    assert len(queue) <= len(full_queue)
    assert set(queue["preset_id"]) == {"throwaway_adrd"}
    assert data.preset_trial_count(narrow) <= data.preset_trial_count(preset_for("adrd"))


def test_a_preset_cannot_blend_profiles() -> None:
    """The review repro: one ADRD group plus one NSCLC group in a single preset.

    Nodes alone do not say which profile owns a row, so the readers bind the owning
    profile too. The NSCLC node adds nothing to an ADRD preset: no NSCLC rows, no
    trial counted once per profile.
    """
    mixed = Preset(
        "adrd",
        "Mixed",
        ("group:alzheimers_disease", "group:other_thoracic_oncology"),
        tuple(
            registry_condition_key(n)
            for n in ("group:alzheimers_disease", "group:other_thoracic_oncology")
        ),
        (),
        "",
        (),
        (),
    )
    data = _data()
    for reader in PROFILE_FRAME_READERS:
        frame = getattr(data, reader)(mixed)
        if "indication_profile_id" in frame.columns:
            if "preset_id" in frame.columns:
                assert set(frame["preset_id"]) <= {"adrd"}, reader
    explorer = data.trial_explorer(mixed)
    assert explorer["nct_id"].is_unique
    assert "indication_profile_id" not in explorer.columns
    assert int(data.overview_metrics(mixed)["total_trials"]) == len(explorer)
    assert len(explorer) <= _adrd_baseline_trials()


def test_trials_without_a_condition_stay_in_the_unassigned_scope(
    registry_preset_project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No-MeSH trials count in registry totals and never leak into a named preset."""
    from src.config import get_config

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(registry_preset_project_root))
    monkeypatch.chdir(registry_preset_project_root)
    get_config.cache_clear()
    import streamlit as st

    st.cache_data.clear()
    st.cache_resource.clear()
    _data()._connection.clear()
    _data().query.clear()
    nct_id = "NCT00000010"
    with duckdb.connect(
        str(registry_preset_project_root / "data/warehouse/clinical_trials.duckdb"),
        read_only=True,
    ) as con:
        assert (
            con.execute(
                "select count(*) from main_marts.bridge_preset_trial "
                "where nct_id = ? and preset_id = 'unassigned' and current_record_flag",
                [nct_id],
            ).fetchone()[0]
            == 1
        )
        assert (
            con.execute(
                "select count(*) from main_marts.bridge_preset_trial "
                "where nct_id = ? and preset_id != 'unassigned' and current_record_flag",
                [nct_id],
            ).fetchone()[0]
            == 0
        )
    data = _data()
    preset = preset_for("adrd")
    explorer = data.trial_explorer(preset)
    metrics = data.overview_metrics(preset)
    assert nct_id not in set(explorer["nct_id"])
    assert metrics["registry_total_trials"] == 10
    assert metrics["total_trials"] == len(explorer) == data.preset_trial_count(preset)


def test_same_timestamp_conflicting_payloads_fails_build(tmp_path: Path) -> None:
    """Ties on started_at_utc with conflicting payloads must fail the build.

    Identical payloads coalesce without error.
    """
    import re
    from dataclasses import replace

    from src.transform.build_silver_entities import CanonicalConflictError
    from tests.fixture_warehouse import (
        base_adrd_run,
        build_fixture_warehouse,
        prepare_fixture_root,
    )

    base = replace(base_adrd_run(), profile="full_catalog", condition="")
    # 1. Identical payloads at same started_at_utc coalesce without failure
    run1 = replace(base, run_id="20260901T100000Z_run1")
    run2 = replace(base, run_id="20260901T100000Z_run2")
    coalesce_root = tmp_path / "coalesce_root"
    build_fixture_warehouse(coalesce_root, runs=[run1, run2])
    with duckdb.connect(
        str(coalesce_root / "data/warehouse/clinical_trials.duckdb"), read_only=True
    ) as con:
        dim_rows = con.execute(
            "select nct_id, snapshot_id from main_marts.dim_registry_trial order by nct_id"
        ).fetchall()
        assert len(dim_rows) == 10
        assert {r[0] for r in dim_rows} == {f"NCT{i:08d}" for i in range(1, 11)}
        assert {r[1] for r in dim_rows} == {"20260901T100000Z_run1"}
        current_bridge_count = con.execute(
            "select count(*) from main_marts.bridge_preset_trial where current_record_flag = true"
        ).fetchone()[0]
        assert current_bridge_count == 10

    # 2. Conflicting payloads at same started_at_utc fail with NCT ID, run IDs and hashes
    conflict_run2 = replace(
        base,
        run_id="20260901T100000Z_run2",
        status_overrides={"NCT00000001": "COMPLETED"},
    )
    conflict_root = tmp_path / "conflict_root"
    with pytest.raises(CanonicalConflictError) as exc_info:
        prepare_fixture_root(conflict_root, runs=[run1, conflict_run2])
    err_msg = str(exc_info.value)
    assert "NCT00000001" in err_msg
    assert "20260901T100000Z_run1" in err_msg
    assert "20260901T100000Z_run2" in err_msg
    assert re.search(
        r"run 20260901T100000Z_run2 \([0-9a-f]{64}\) vs run 20260901T100000Z_run1 \([0-9a-f]{64}\)",
        err_msg,
    )


def test_a_preset_with_unknown_nodes_is_told_apart_from_an_unrefreshed_one() -> None:
    """A refreshed profile whose nodes are all absent is a taxonomy problem, not a missing run."""
    data = _data()
    node = "group:no_such_group"
    typo = Preset("adrd", "Typo", (node,), (registry_condition_key(node),), (), "", (), ())
    assert data._nodes_missing(typo) is True
    assert data._nodes_missing(preset_for("adrd")) is False
    # No dim_condition rows for the profile at all: the "not yet refreshed" state.
    assert data._nodes_missing(preset_for("full_catalog")) is False


def test_every_shipped_profile_yields_a_preset() -> None:
    presets = load_presets()
    assert {p.preset_id for p in presets} >= set(PRESET_IDS)
    for p in presets:
        assert isinstance(p, Preset) and p.node_ids and len(p.node_ids) == len(set(p.node_ids))
        assert p.registry_condition_keys == tuple(registry_condition_key(n) for n in p.node_ids)
    adrd = preset_for("adrd")
    assert "group:alzheimers_disease" in adrd.node_ids
    assert adrd.study_type == "INTERVENTIONAL" and adrd.statuses
    assert preset_from_profile(ProfileRegistry().get("adrd")) == adrd


def test_the_double_count_caption_is_gone() -> None:
    from streamlit.testing.v1 import AppTest

    def page():
        from components.profile import render_preset_selector

        render_preset_selector()

    at = AppTest.from_function(page).run()
    assert not at.exception, at.exception
    selector = next(w for w in at.sidebar.selectbox if w.key == "indication_profile_selector")
    assert selector.label == "Indication preset"
    captions = " ".join(str(c.value) for c in at.sidebar.caption).lower()
    assert "additive" not in captions and "counted once" not in captions
    assert "default filters" in captions


_PHASE4A_PARITY_MODELS = {
    "fct_trial_snapshot": "fct_registry_trial_snapshot",
    "fct_trial_site": "fct_registry_trial_site",
    "mart_trial_activity": "mart_registry_trial_activity",
    "mart_site_overlap": "mart_registry_site_overlap",
    "mart_condition_geography_trends": "mart_registry_condition_geography_trends",
    "mart_recruiting_competition": "mart_registry_recruiting_competition",
    "mart_feasibility_priority_queue": "mart_registry_feasibility_priority_queue",
    "mart_baseline_demographics_coverage": "mart_registry_baseline_demographics_coverage",
    "mart_trial_similarity": "mart_registry_trial_similarity",
}


@pytest.mark.parametrize(
    ("preset_id", "mesh_entry"),
    [
        ("adrd", {"id": "D000544", "term": "Alzheimer Disease"}),
        ("oncology_nsclc", {"id": "D002289", "term": "Carcinoma, Non-Small-Cell Lung"}),
    ],
)
def test_phase4a_registry_marts_match_146_baseline(
    tmp_path: Path, preset_id: str, mesh_entry: dict[str, str]
) -> None:
    """Phase 4a registry/preset marts match the #146 baseline for ADRD and NSCLC.

    Projecting each *_registry_* mart onto the legacy baseline columns (and ignoring
    surrogate key hashes that intentionally dropped indication_profile_id plus
    record_hash which reflects injected derivedSection MeSH tags) yields exact
    row counts and identical non-key cell values within baseline tolerance.
    """
    import os
    from dataclasses import replace

    from tests.fixture_warehouse import base_adrd_run, base_nsclc_run, build_fixture_warehouse

    base = base_adrd_run() if preset_id == "adrd" else base_nsclc_run()
    mesh = {"conditionBrowseModule": {"meshes": [mesh_entry]}}
    run = replace(
        base,
        profile="full_catalog",
        condition="",
        study_overrides={f"NCT{i:08d}": {"derivedSection": mesh} for i in range(1, 11)},
    )
    root = tmp_path / f"parity_{preset_id}"
    build_fixture_warehouse(root, runs=[run])
    baseline = load_baseline()

    start = Path.cwd()
    os.chdir(root)
    try:
        with duckdb.connect(
            str(root / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            for legacy_name, reg_name in _PHASE4A_PARITY_MODELS.items():
                expected_doc = baseline[legacy_name]
                cols = expected_doc["columns"]
                p_idx = cols.index("indication_profile_id")
                ignore_cols = {
                    c
                    for c in cols
                    if c.endswith("_key")
                    and c not in ("registry_trial_key", "registry_condition_key")
                }
                if legacy_name == "fct_trial_snapshot":
                    # Study JSON includes synthetic derivedSection MeSH tags so preset
                    # selection matches in full_catalog mode, changing record_hash only.
                    ignore_cols.add("record_hash")
                compare_indices = [i for i, c in enumerate(cols) if c not in ignore_cols]

                def sort_key(r: list[object], idx: list[int] = compare_indices) -> str:
                    return json.dumps([r[i] for i in idx], sort_keys=True)

                expected_rows = sorted(
                    (r for r in expected_doc["rows"] if r[p_idx] == preset_id),
                    key=sort_key,
                )

                if reg_name in ("fct_registry_trial_snapshot", "fct_registry_trial_site"):
                    reg_cols = [
                        r[0] for r in con.execute(f"describe main_marts.{reg_name}").fetchall()
                    ]
                    proj = []
                    for c in cols:
                        if c == "indication_profile_id":
                            proj.append(f"'{preset_id}' as indication_profile_id")
                        elif c == "trial_key" and c not in reg_cols:
                            proj.append("t.registry_trial_key as trial_key")
                        elif c == "condition_group_count":
                            proj.append(
                                "(select count(distinct m.condition_group) "
                                "from main_intermediate.int_registry_preset_condition_mapping m "
                                f"where m.preset_id = '{preset_id}' "
                                "and m.snapshot_id = t.snapshot_id and m.nct_id = t.nct_id) "
                                "as condition_group_count"
                            )
                        else:
                            proj.append(f"t.{c}")
                    if reg_name == "fct_registry_trial_snapshot":
                        sql = (
                            f"select {', '.join(proj)} from main_marts.{reg_name} t "
                            "inner join main_marts.bridge_preset_trial b "
                            "on b.nct_id = t.nct_id and b.snapshot_id = t.snapshot_id "
                            f"and b.preset_id = '{preset_id}'"
                        )
                    else:
                        sql = (
                            f"select {', '.join(proj)} from main_marts.{reg_name} t "
                            "where exists (select 1 from main_marts.bridge_preset_trial b "
                            f"where b.nct_id = t.nct_id and b.preset_id = '{preset_id}' "
                            "and b.current_record_flag)"
                        )
                else:
                    proj = [
                        (
                            "preset_id as indication_profile_id"
                            if c == "indication_profile_id"
                            else c
                        )
                        for c in cols
                    ]
                    sql = (
                        f"select {', '.join(proj)} from main_marts.{reg_name} "
                        f"where preset_id = '{preset_id}'"
                    )

                def _norm(v: object) -> object:
                    return v if v is None or isinstance(v, bool | int | float | str) else str(v)

                actual_rows = sorted(
                    ([_norm(v) for v in row] for row in con.execute(sql).fetchall()),
                    key=sort_key,
                )
                assert len(actual_rows) == len(expected_rows), (
                    f"{preset_id}/{reg_name}: {len(actual_rows)} != {len(expected_rows)}"
                )
                for want, got in zip(expected_rows, actual_rows, strict=True):
                    for col_name, w, g in zip(cols, want, got, strict=True):
                        if col_name in ignore_cols:
                            continue
                        assert cells_match(w, g), (
                            f"{preset_id}/{reg_name} col {col_name}: {w!r} != {g!r}"
                        )
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_condition_access_rates "
                    "where mesh_id = ?",
                    [mesh_entry["id"]],
                ).fetchone()[0]
                > 0
            )
    finally:
        os.chdir(start)


def test_phase4a_canonical_observations_and_preset_isolation(
    registry_preset_project_root: Path,
) -> None:
    """Canonical facts deduplicate before expanding sites/conditions; presets filter at read time.

    - Profile-only pull (2026-09-22, NCT00000095, and TERMINATED override on NCT00000001)
      is excluded from fct_registry_trial_snapshot, fct_registry_trial_site, and all
      preset-scoped Phase 4a marts.
    - Unassigned trial NCT00000010 is in fct_registry_trial_snapshot and excluded from
      adrd/shared_preset analytical marts.
    - Canonical access/prevalence marts build cleanly without indication_profile_id.
    """
    warehouse = registry_preset_project_root / "data/warehouse/clinical_trials.duckdb"
    with duckdb.connect(str(warehouse), read_only=True) as con:
        assert (
            con.execute(
                "select count(*) from main_marts.fct_registry_trial_snapshot "
                "where nct_id = 'NCT00000095'"
            ).fetchone()[0]
            == 0
        )
        assert (
            con.execute(
                "select count(*) from main_marts.fct_registry_trial_site "
                "where nct_id = 'NCT00000095'"
            ).fetchone()[0]
            == 0
        )
        assert con.execute(
            "select overall_status, enrollment_count, lead_sponsor_name, current_record_flag "
            "from main_marts.fct_registry_trial_snapshot "
            "where nct_id = 'NCT00000001' and current_record_flag = true"
        ).fetchall() == [("COMPLETED", 700, "Latest Sponsor", True)]

        assert (
            con.execute(
                "select count(*) from main_marts.fct_registry_trial_snapshot "
                "where nct_id = 'NCT00000010' and current_record_flag = true"
            ).fetchone()[0]
            == 1
        )
        for pid in ("adrd", "shared_preset"):
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_trial_activity "
                    "where preset_id = ?",
                    [pid],
                ).fetchone()[0]
                > 0
            )
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_recruiting_competition "
                    "where preset_id = ?",
                    [pid],
                ).fetchone()[0]
                > 0
            )
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_site_overlap "
                    "where preset_id = ?",
                    [pid],
                ).fetchone()[0]
                > 0
            )
        assert (
            con.execute(
                "select count(*) from main_marts.mart_registry_trial_activity "
                "where preset_id = 'unassigned'"
            ).fetchone()[0]
            == 0
        )
        assert (
            con.execute(
                "select count(*) from main_marts.mart_registry_feasibility_priority_queue "
                "where preset_id = 'unassigned'"
            ).fetchone()[0]
            == 0
        )

        for access_mart in (
            "mart_registry_condition_access_rates",
            "mart_registry_participation_prevalence_ratio",
            "mart_registry_trial_access_by_geo",
            "mart_registry_trial_access_by_stratum",
        ):
            cols = {r[0] for r in con.execute(f"describe main_marts.{access_mart}").fetchall()}
            assert "indication_profile_id" not in cols, access_mart


def _similarity_equivalence_diff(con: duckdb.DuckDBPyConnection) -> int:
    row = con.execute(
        """
        with expected as (
            select r.*
            from main_marts.mart_registry_trial_similarity_reference r
            semi join main_intermediate.int_registry_similarity_candidates c
                on r.preset_id = c.preset_id
                and r.nct_id_a = c.nct_id_a
                and r.nct_id_b = c.nct_id_b
        ),
        reranked as (
            select
                *,
                row_number() over (
                    partition by preset_id, nct_id_a
                    order by similarity_score desc, nct_id_b asc
                ) as expected_rank
            from expected
        ),
        expected_top25 as (
            select * exclude (expected_rank) replace (expected_rank as similarity_rank)
            from reranked
            where expected_rank <= 25
        )
        select count(*) from (
            (
                select * from main_marts.mart_registry_trial_similarity
                except
                select * from expected_top25
            )
            union all
            (
                select * from expected_top25
                except
                select * from main_marts.mart_registry_trial_similarity
            )
        )
        """
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_phase4a_similarity_reference_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mart_registry_trial_similarity matches complete reference restricted to candidates."""
    import os
    from dataclasses import replace

    from tests.fixture_warehouse import AddedStudy, base_adrd_run, build_fixture_warehouse

    mesh = {"conditionBrowseModule": {"meshes": [{"id": "D000544", "term": "Alzheimer Disease"}]}}
    # Case 1: >25 valid same-phase candidates verify top-25 cap & exact equivalence.
    added_candidates = tuple(
        AddedStudy(
            nct_id=f"NCT{i:08d}",
            clone_of="NCT00000001",
            overall_status="RECRUITING",
            phase="PHASE3",
            condition="Alzheimer Disease",
        )
        for i in range(100, 130)
    )
    overrides_1 = {
        "NCT00000001": {"derivedSection": mesh},
        "NCT00000002": {"derivedSection": mesh},
        **{s.nct_id: {"derivedSection": mesh} for s in added_candidates},
    }
    run_1 = replace(
        base_adrd_run(),
        profile="full_catalog",
        condition="",
        added=added_candidates,
        study_overrides=overrides_1,
    )
    root_1 = tmp_path / "similarity_ref_cap"
    build_fixture_warehouse(
        root_1,
        runs=[run_1],
        dbt_vars={"build_similarity_reference": True, "similarity_reference_top_n": 1000},
    )
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(root_1))
    start = Path.cwd()
    os.chdir(root_1)
    try:
        with duckdb.connect(
            str(root_1 / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            assert _similarity_equivalence_diff(con) == 0
            max_per_trial = con.execute(
                "select max(c) from (select preset_id, nct_id_a, count(*) c "
                "from main_marts.mart_registry_trial_similarity group by 1, 2)"
            ).fetchone()[0]
            assert max_per_trial == 25
    finally:
        os.chdir(start)

    # Case 2: 30 higher-scoring PHASE2 noncandidates + 1 lower-scoring PHASE3 candidate
    # proves noncandidate filtering occurs before top-25 ranking (would fail if reference
    # were truncated at 25 before semi-joining int_registry_similarity_candidates).
    noncandidates = tuple(
        AddedStudy(
            nct_id=f"NCT{i:08d}",
            clone_of="NCT00000001",
            overall_status="RECRUITING",
            phase="PHASE2",
            condition="Alzheimer Disease",
        )
        for i in range(100, 130)
    )
    valid_candidate = AddedStudy(
        nct_id="NCT00000099",
        clone_of="NCT00000001",
        overall_status="RECRUITING",
        phase="PHASE3",
        condition="Alzheimer Disease",
        location=("Miami Memory Center", "Miami", "FL"),
    )
    overrides_2 = {
        "NCT00000001": {"derivedSection": mesh},
        "NCT00000099": {
            "derivedSection": mesh,
            "designModule": {
                "studyType": "OBSERVATIONAL",
                "phases": ["PHASE3"],
                "enrollmentInfo": {"count": 10, "type": "Actual"},
            },
            "armsInterventionsModule": {"interventions": [{"type": "BEHAVIORAL", "name": "Diet"}]},
        },
        **{s.nct_id: {"derivedSection": mesh} for s in noncandidates},
    }
    run_2 = replace(
        base_adrd_run(),
        profile="full_catalog",
        condition="",
        added=(*noncandidates, valid_candidate),
        study_overrides=overrides_2,
    )
    root_2 = tmp_path / "similarity_ref_noncand"
    build_fixture_warehouse(
        root_2,
        runs=[run_2],
        dbt_vars={"build_similarity_reference": True, "similarity_reference_top_n": 1000},
    )
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(root_2))
    os.chdir(root_2)
    try:
        with duckdb.connect(
            str(root_2 / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            ref_rank = con.execute(
                "select similarity_rank from main_marts.mart_registry_trial_similarity_reference "
                "where preset_id = 'adrd' and nct_id_a = 'NCT00000001' "
                "and nct_id_b = 'NCT00000099'"
            ).fetchone()
            assert ref_rank is not None and ref_rank[0] > 25
            mart_row = con.execute(
                "select similarity_rank from main_marts.mart_registry_trial_similarity "
                "where preset_id = 'adrd' and nct_id_a = 'NCT00000001' "
                "and nct_id_b = 'NCT00000099'"
            ).fetchone()
            assert mart_row is not None and mart_row[0] <= 25
            assert _similarity_equivalence_diff(con) == 0
    finally:
        os.chdir(start)


def test_phase4a_similarity_geography_does_not_borrow_older_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent current sites remain absent; similarity must not borrow an older snapshot's states."""
    import os
    from dataclasses import replace
    from datetime import timedelta

    from tests.fixture_warehouse import AddedStudy, base_adrd_run, build_fixture_warehouse

    mesh = {"conditionBrowseModule": {"meshes": [{"id": "D000544", "term": "Alzheimer Disease"}]}}
    clone = AddedStudy(
        nct_id="NCT00000099",
        clone_of="NCT00000001",
        overall_status="RECRUITING",
        phase="PHASE3",
        condition="Alzheimer Disease",
    )
    base = base_adrd_run()
    run_1 = replace(
        base,
        profile="full_catalog",
        condition="",
        added=(clone,),
        study_overrides={
            "NCT00000001": {"derivedSection": mesh},
            "NCT00000099": {"derivedSection": mesh},
        },
    )
    run_2 = replace(
        base,
        profile="full_catalog",
        condition="",
        run_id="20260908T120000Z_fixture02",
        started_at=base.started_at + timedelta(days=7),
        added=(clone,),
        study_overrides={
            "NCT00000001": {"derivedSection": mesh, "contactsLocationsModule": {"locations": []}},
            "NCT00000099": {"derivedSection": mesh, "contactsLocationsModule": {"locations": []}},
        },
    )
    root = tmp_path / "sim_geo_removed"
    build_fixture_warehouse(root, runs=[run_1, run_2])
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(root))
    start = Path.cwd()
    os.chdir(root)
    try:
        with duckdb.connect(
            str(root / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            assert (
                con.execute(
                    "select site_count_us from main_marts.fct_registry_trial_snapshot "
                    "where nct_id = 'NCT00000001' and current_record_flag"
                ).fetchone()[0]
                == 0
            )
            states = con.execute(
                "select nct_id, states "
                "from main_intermediate.int_registry_trial_comparability_features "
                "where preset_id = 'adrd' and nct_id in ('NCT00000001', 'NCT00000099') "
                "order by nct_id"
            ).fetchall()
            assert states == [("NCT00000001", []), ("NCT00000099", [])]
            geo_row = con.execute(
                "select geography_overlap, weighted_geography_overlap "
                "from main_marts.mart_registry_trial_similarity "
                "where preset_id = 'adrd' and nct_id_a = 'NCT00000001' "
                "and nct_id_b = 'NCT00000099'"
            ).fetchone()
            assert geo_row == (0, 0.0)
    finally:
        os.chdir(start)


def test_phase4a_empty_current_preset_does_not_resurrect_historical_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a current authoritative preset has zero members, latest marts stay empty."""
    import os
    from dataclasses import replace
    from datetime import timedelta

    from tests.fixture_warehouse import base_adrd_run, build_fixture_warehouse

    mesh = {"conditionBrowseModule": {"meshes": [{"id": "D000544", "term": "Alzheimer Disease"}]}}
    no_mesh = {"conditionBrowseModule": {"meshes": []}}
    base = base_adrd_run()
    run_1 = replace(
        base,
        profile="full_catalog",
        condition="",
        study_overrides={f"NCT{i:08d}": {"derivedSection": mesh} for i in range(1, 11)},
    )
    run_2 = replace(
        base,
        profile="full_catalog",
        condition="",
        run_id="20260908T120000Z_fixture02",
        started_at=base.started_at + timedelta(days=7),
        study_overrides={
            f"NCT{i:08d}": {
                "derivedSection": no_mesh,
                "conditionsModule": {"conditions": []},
            }
            for i in range(1, 11)
        },
    )
    root = tmp_path / "empty_current_preset"
    build_fixture_warehouse(root, runs=[run_1, run_2])
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(root))
    start = Path.cwd()
    os.chdir(root)
    try:
        with duckdb.connect(
            str(root / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            bridge = con.execute(
                "select preset_id, count(*) from main_marts.bridge_preset_trial "
                "where current_record_flag group by 1 order by 1"
            ).fetchall()
            assert bridge == [("unassigned", 10)]
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_feasibility_priority_queue "
                    "where preset_id = 'adrd'"
                ).fetchone()[0]
                == 0
            )
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_baseline_demographics_coverage "
                    "where preset_id = 'adrd'"
                ).fetchone()[0]
                == 0
            )
        _clear_reader_caches()
        data = _data()
        adrd = preset_for("adrd")
        assert data.site_overlap(adrd).empty
        assert int(data.overview_metrics(adrd)["listed_facilities"]) == 0
        assert data.metric_audit_observations(adrd, "facility").empty
        assert data.access_rates(adrd).empty
        assert data.county_access(adrd).empty
        assert data.participation_prevalence(adrd).empty
    finally:
        os.chdir(start)


def test_phase4a_access_and_prevalence_marts_numerical_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Populated numerical verification and isolation for the 4 MeSH access/prevalence marts."""
    import csv
    import os
    from datetime import timedelta

    from tests.conftest import FIXTURE_SNAPSHOT_DAY
    from tests.fixture_warehouse import AddedStudy, FixtureRun, build_fixture_warehouse

    # 1. Access rates, geo access, and stratum access over populated access_geo fixture.
    gaz_dir = ROOT / "tests" / "fixtures" / "access_geo" / "gazetteer"
    monkeypatch.setenv("CTI_GAZETTEER_DIR", str(gaz_dir))
    nsclc_mesh = {
        "conditionBrowseModule": {
            "meshes": [{"id": "D002289", "term": "Carcinoma, Non-Small-Cell Lung"}]
        }
    }
    nsclc_study = AddedStudy(
        nct_id="NCT99720098",
        clone_of="NCT99720001",
        overall_status="RECRUITING",
        condition="Non-Small Cell Lung Cancer",
        location=("Johns Hopkins Hospital", "Baltimore", "MD"),
    )
    unassigned_study = AddedStudy(
        nct_id="NCT99720099",
        clone_of="NCT99720001",
        overall_status="RECRUITING",
        condition="Unspecified Condition",
        location=("Austin Site", "Austin", "TX"),
    )
    access_run_1 = FixtureRun(
        profile="full_catalog",
        run_id="20260901T150000Z_access1",
        started_at=FIXTURE_SNAPSHOT_DAY + timedelta(hours=15),
        condition="",
        fixture_dir="access_geo",
    )
    access_run_2 = FixtureRun(
        profile="full_catalog",
        run_id="20260908T150000Z_access2",
        started_at=FIXTURE_SNAPSHOT_DAY + timedelta(days=7, hours=15),
        condition="",
        fixture_dir="access_geo",
        added=(nsclc_study, unassigned_study),
        study_overrides={
            "NCT99720098": {"derivedSection": nsclc_mesh},
            "NCT99720099": {"derivedSection": {"conditionBrowseModule": {"meshes": []}}},
        },
    )
    # Profile-only run on later date must not override canonical MeSH access marts.
    access_profile_override = FixtureRun(
        profile="adrd",
        run_id="20260915T150000Z_access_profile_only",
        started_at=FIXTURE_SNAPSHOT_DAY + timedelta(days=14, hours=15),
        condition="Alzheimer Disease",
        fixture_dir="access_geo",
        status_overrides={"NCT99720001": "TERMINATED"},
    )
    access_root = tmp_path / "access_4a"
    build_fixture_warehouse(access_root, runs=[access_run_1, access_run_2, access_profile_override])
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(access_root))
    start = Path.cwd()
    os.chdir(access_root)
    try:
        with duckdb.connect(
            str(access_root / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            # Condition access rates: exact per-100k and per-1k-est-cases math,
            # with unassigned TX excluded.
            assert (
                con.execute(
                    "select count(*) from main_marts.mart_registry_condition_access_rates "
                    "where state_code = 'TX'"
                ).fetchone()[0]
                == 0
            )
            adrd_md = con.execute(
                "select recruiting_trial_count, population, recruiting_trials_per_100k, "
                "burden_denominator_available, estimated_cases, recruiting_trials_per_1k_est_cases "
                "from main_marts.mart_registry_condition_access_rates "
                "where mesh_id = 'D000544' and state_code = 'MD'"
            ).fetchone()
            assert adrd_md is not None
            assert adrd_md[0] == 1
            assert adrd_md[2] == pytest.approx(round(100000.0 * 1 / adrd_md[1], 4))
            assert adrd_md[3] is False
            assert adrd_md[4] is None and adrd_md[5] is None

            nsclc_md = con.execute(
                "select recruiting_trial_count, population, recruiting_trials_per_100k, "
                "burden_denominator_available, estimated_cases, recruiting_trials_per_1k_est_cases "
                "from main_marts.mart_registry_condition_access_rates "
                "where mesh_id = 'D002289' and state_code = 'MD'"
            ).fetchone()
            assert nsclc_md is not None
            assert nsclc_md[0] == 1 and nsclc_md[3] is True and nsclc_md[4] > 0
            assert nsclc_md[5] == pytest.approx(round(1000.0 * 1 / nsclc_md[4], 4))

            # Geo access: Baltimore exact match, ring counts, and ancestor D003704 rollup.
            balt = con.execute(
                "select sites_total, sites_exact, sites_zip_approx, sites_city_approx, "
                "sites_excluded, exact_coordinate_share, coverage_confidence, "
                "within_25mi, within_50mi, within_100mi "
                "from main_marts.mart_registry_trial_access_by_geo "
                "where mesh_id = 'D000544' and county_fips = '24510'"
            ).fetchone()
            assert balt == (4, 1, 1, 1, 1, pytest.approx(1 / 3, abs=1e-4), "low", True, True, True)
            assert con.execute(
                "select sites_total, sites_exact from main_marts.mart_registry_trial_access_by_geo "
                "where mesh_id = 'D003704' and county_fips = '10003'"
            ).fetchone() == (5, 2)

            # Stratum access: exact population share ratios & radius monotonicity.
            overall = con.execute(
                "select population, population_within_25mi, population_within_50mi, "
                "population_within_100mi, share_within_25mi, share_within_50mi, share_within_100mi "
                "from main_marts.mart_registry_trial_access_by_stratum "
                "where mesh_id = 'D000544' and stratum_type = 'overall' and stratum_value = 'all'"
            ).fetchone()
            assert overall is not None
            pop, p25, p50, p100, s25, s50, s100 = overall
            assert 0 < p25 <= p50 <= p100 <= pop
            assert s25 == pytest.approx(round(p25 / pop, 4))
            assert s50 == pytest.approx(round(p50 / pop, 4))
            assert s100 == pytest.approx(round(p100 / pop, 4))

        _clear_reader_caches()
        data = _data()
        adrd_rates = data.access_rates(preset_for("adrd"))
        nsclc_rates = data.access_rates(preset_for("oncology_nsclc"))
        assert not adrd_rates.empty
        assert "indication_profile_id" not in adrd_rates.columns
        assert "D000544" in set(adrd_rates["mesh_id"])
        assert "D002289" not in set(adrd_rates["mesh_id"])
        assert "TX" not in set(adrd_rates["state_code"])
        assert not nsclc_rates.empty
        assert "indication_profile_id" not in nsclc_rates.columns
        assert "D002289" in set(nsclc_rates["mesh_id"])
        assert "D000544" not in set(nsclc_rates["mesh_id"])

        adrd_county = data.county_access(preset_for("adrd"))
        nsclc_county = data.county_access(preset_for("oncology_nsclc"))
        assert not adrd_county.empty
        assert "indication_profile_id" not in adrd_county.columns
        assert {"D000544", "D003704"}.issubset(set(adrd_county["mesh_id"]))
        assert "D002289" not in set(adrd_county["mesh_id"])
        assert not nsclc_county.empty
        assert "indication_profile_id" not in nsclc_county.columns
        assert "D002289" in set(nsclc_county["mesh_id"])
        assert "D000544" not in set(nsclc_county["mesh_id"])
    finally:
        os.chdir(start)

    # 2. Participation-to-prevalence ratio over populated bronze_snapshot_ratio fixture.
    unassigned_ratio = AddedStudy(
        nct_id="NCT99750099",
        clone_of="NCT99750011",
        overall_status="COMPLETED",
        condition="Unspecified Condition",
    )
    ratio_run_1 = FixtureRun(
        profile="full_catalog",
        run_id="20260901T150000Z_ratio1",
        started_at=FIXTURE_SNAPSHOT_DAY + timedelta(hours=15),
        condition="",
        fixture_dir="bronze_snapshot_ratio",
    )
    ratio_run_2 = FixtureRun(
        profile="full_catalog",
        run_id="20260908T150000Z_ratio2",
        started_at=FIXTURE_SNAPSHOT_DAY + timedelta(days=7, hours=15),
        condition="",
        fixture_dir="bronze_snapshot_ratio",
        added=(unassigned_ratio,),
        study_overrides={
            "NCT99750099": {"derivedSection": {"conditionBrowseModule": {"meshes": []}}},
        },
    )
    ratio_profile_override = FixtureRun(
        profile="adrd",
        run_id="20260915T150000Z_ratio_profile_only",
        started_at=FIXTURE_SNAPSHOT_DAY + timedelta(days=14, hours=15),
        condition="Alzheimer Disease",
        fixture_dir="bronze_snapshot_ratio",
        status_overrides={"NCT99750011": "TERMINATED"},
    )
    ratio_root = tmp_path / "ratio_4a"
    build_fixture_warehouse(ratio_root, runs=[ratio_run_1, ratio_run_2, ratio_profile_override])
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(ratio_root))

    with (ROOT / "dbt_clinical_trials/seeds/burden_demographic_share.csv").open(
        encoding="utf-8", newline=""
    ) as f:
        burden_rows = list(csv.DictReader(f))
    burden_sex = {
        r["group_label"]: int(r["annual_cases"]) for r in burden_rows if r["dimension"] == "sex"
    }
    expected_female_burden = burden_sex["Female"] / (burden_sex["Female"] + burden_sex["Male"])

    os.chdir(ratio_root)
    try:
        with duckdb.connect(
            str(ratio_root / "data/warehouse/clinical_trials.duckdb"), read_only=True
        ) as con:
            female = con.execute(
                "select group_participants, dimension_participants, participation_share, "
                "burden_share, participation_prevalence_ratio, ratio_ci_low, ratio_ci_high, "
                "comparison_basis "
                "from main_marts.mart_registry_participation_prevalence_ratio "
                "where mesh_id = 'D002289' and time_window = '2020-2024' "
                "and dimension = 'sex' and group_label = 'Female'"
            ).fetchone()
            assert female is not None
            assert female[0] == 239 and female[1] == 577
            assert female[2] == pytest.approx(239 / 577)
            assert female[3] == pytest.approx(expected_female_burden)
            assert female[4] == pytest.approx((239 / 577) / expected_female_burden)
            assert female[5] < female[4] < female[6]
            assert female[7] == "participation_vs_burden"

            eth = con.execute(
                "select trials_reporting_dimension_count, reporting_trials_share, "
                "group_participants, dimension_participants, low_n_flag "
                "from main_marts.mart_registry_participation_prevalence_ratio "
                "where mesh_id = 'D002289' and time_window = '2020-2024' "
                "and dimension = 'ethnicity' and group_label = 'Hispanic or Latino'"
            ).fetchone()
            assert eth == (4, pytest.approx(4 / 5), 23, 492, True)

            suppressed = con.execute(
                "select suppressed_flag, group_trial_count, group_participants, "
                "participation_prevalence_ratio "
                "from main_marts.mart_registry_participation_prevalence_ratio "
                "where mesh_id = 'D002289' and time_window = '2015-2019' "
                "and dimension = 'sex' and group_label = 'Female'"
            ).fetchone()
            assert suppressed == (True, 2, None, None)

            adrd_female = con.execute(
                "select comparison_basis, burden_denominator_available, "
                "group_participants, low_n_flag "
                "from main_marts.mart_registry_participation_prevalence_ratio "
                "where mesh_id = 'D000544' and time_window = '2020-2024' "
                "and dimension = 'sex' and group_label = 'Female'"
            ).fetchone()
            assert adrd_female == ("participant_composition_only", False, 145, True)

        _clear_reader_caches()
        data = _data()
        adrd_prev = data.participation_prevalence(preset_for("adrd"))
        nsclc_prev = data.participation_prevalence(preset_for("oncology_nsclc"))
        assert not adrd_prev.empty
        assert "indication_profile_id" not in adrd_prev.columns
        assert "D000544" in set(adrd_prev["mesh_id"])
        assert "D002289" not in set(adrd_prev["mesh_id"])
        assert not nsclc_prev.empty
        assert "indication_profile_id" not in nsclc_prev.columns
        assert "D002289" in set(nsclc_prev["mesh_id"])
        assert "D000544" not in set(nsclc_prev["mesh_id"])
    finally:
        os.chdir(start)
