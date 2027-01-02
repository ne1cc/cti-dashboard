"""Run-directory retention: what may be deleted, and what must never be.

The invariant under test is not "old runs disappear" — it is that a *refreshable*
profile's bronze is never removed while its silver is absent, because
build_silver_entities raises FileNotFoundError for a missing bronze dir and the
transform then has no input to re-derive that run from
(src/transform/build_silver_entities.py:59). An ``ingest_only`` profile has no
silver and no transform ever, so that guard is skipped for it and its bronze
honors ``bronze_runs_to_keep`` — otherwise the largest consumer on the volume
would be unbounded.

Every deletion in this file lands inside a pytest ``tmp_path``: the fixtures
point ``CTI_PROJECT_ROOT`` at a temp copy of the config tree, ``tests/conftest.py``
clears the cached config and profile registry around every test, and the one test
that drives a real prune through the CLI injects a registry it built itself.
"""

import re
import shutil
from pathlib import Path

import pytest

from src.ingest.snapshot_manifest import IngestionManifest, write_manifest, write_summary
from src.utils.dates import utc_now
from src.utils.retention import (
    PrunedRun,
    RetentionConfig,
    RetentionError,
    prune_all,
    prune_profile,
    runs_to_prune,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ADRD_PROFILE_YAML = REPO_ROOT / "config/profiles/adrd.yml"
ONCOLOGY_PROFILE_YAML = REPO_ROOT / "config/profiles/oncology_nsclc.yml"
FULL_CATALOG_PROFILE_YAML = REPO_ROOT / "config/profiles/full_catalog.yml"


MINIMAL_RETENTION_YAML = """\
profile:
  id: test_ind
  display_name: Test Indication
  ingest_only: true

api:
  base_url: https://clinicaltrials.gov/api/v2
  query_params: {}

paths:
  bronze_api_responses: data/bronze/test_ind/api_responses
  bronze_manifests: data/bronze/test_ind/manifests
  silver: data/silver
  gold: data/gold
  duckdb: data/warehouse/x.duckdb
  quarantine: data/bronze/test_ind/manifests/quarantine

retention:
  bronze_runs_to_keep: 3
  snapshot_runs_to_keep: 4
"""


def _temp_config_tree(root: Path) -> Path:
    """Copy the real ``config/`` tree into a temp project root.

    ``load_profile()`` resolves a profile's taxonomy and
    the shared silver/gold/duckdb paths against ``project_root()``, and the registry
    discovers profiles from ``project_root()/config/profiles`` — so a temp root
    needs those files before a profile can be pointed at it.
    ``project_config.yml`` is deliberately *not* copied: the
    ``project_root_tmp`` fixture writes its own, without a retention block, so
    the defaults stay under test.

    ``dirs_exist_ok`` because ``project_root_tmp`` now copies the same tree
    itself: without it the re-copy raises ``FileExistsError`` on the directory
    that is already there, and the files it rewrites are identical anyway.
    """
    dst = root / "config"
    dst.mkdir(parents=True, exist_ok=True)
    for src in sorted((REPO_ROOT / "config").glob("*.yml")):
        if src.name != "project_config.yml":
            shutil.copy(src, dst / src.name)
    shutil.copytree(REPO_ROOT / "config/profiles", dst / "profiles", dirs_exist_ok=True)
    return dst


def _mk_run(cfg, run_id: str, *, status: str = "success", with_silver: bool = True) -> None:
    manifest = IngestionManifest(
        ingestion_run_id=run_id,
        query_hash=f"hash{run_id[-4:]}",
        endpoint="https://clinicaltrials.gov/api/v2/studies",
        condition="Alzheimer Disease",
        params={"query.cond": "Alzheimer Disease"},
        mode="incremental",
        status=status,
        started_at_utc=utc_now(),
        ended_at_utc=utc_now(),
        page_count=1,
        record_count=10,
        total_count_reported=10,
    )
    write_manifest(cfg.paths.bronze_manifests, manifest)
    write_summary(cfg.paths.bronze_manifests, manifest)
    page_dir = cfg.paths.bronze_api_responses / f"run_id={run_id}"
    page_dir.mkdir(parents=True, exist_ok=True)
    (page_dir / "page=00001.json").write_text('{"studies": []}', encoding="utf-8")
    if with_silver:
        entity_dir = cfg.paths.silver / "silver_trials"
        entity_dir.mkdir(parents=True, exist_ok=True)
        (entity_dir / f"run_id={run_id}.parquet").write_bytes(b"PAR1")
        # The per-run reports src/quality/profiling.py and
        # src/transform/silver_stats.py write, in the underscore-prefixed dirs
        # that are reports rather than dbt-globbed entities.
        reports = cfg.paths.silver / "_profiles"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"profile_{run_id}.json").write_text("{}", encoding="utf-8")
        stats = cfg.paths.silver / "_transform_stats"
        stats.mkdir(parents=True, exist_ok=True)
        (stats / f"run_id={run_id}.json").write_text("{}", encoding="utf-8")


@pytest.fixture()
def profile_with_runs(project_root_tmp: Path, request):
    """A real adrd-shaped profile tree with N success runs."""
    from src.profiles import load_profile

    count = getattr(request, "param", 4)
    _temp_config_tree(project_root_tmp)
    profile = load_profile(ADRD_PROFILE_YAML)
    cfg = profile.config
    for i in range(count):
        _mk_run(cfg, f"2026090{i + 1}T000000Z_run{i:08d}")
    return profile


# ---------------------------------------------------------------------------
# runs_to_prune: the ordering the whole module rests on
# ---------------------------------------------------------------------------


def test_runs_to_prune_keeps_the_newest():
    ids = [f"2026090{i}T000000Z_x" for i in range(1, 6)]
    assert runs_to_prune(ids, keep=2) == ids[:3]
    assert runs_to_prune(ids, keep=10) == []
    assert runs_to_prune([], keep=1) == []


def test_runs_to_prune_returns_oldest_first_for_unordered_input():
    """ingestion_run_id is UTC-compact, so sorted() *is* chronological; a caller
    that hands over a shuffled list still gets the oldest victims first."""
    ids = ["20260903T000000Z_c", "20260901T000000Z_a", "20260902T000000Z_b"]
    assert runs_to_prune(ids, keep=1) == ["20260901T000000Z_a", "20260902T000000Z_b"]


def test_runs_to_prune_rejects_a_negative_keep():
    with pytest.raises(RetentionError, match="keep must be >= 0"):
        runs_to_prune(["20260901T000000Z_a"], keep=-1)


# ---------------------------------------------------------------------------
# The two horizons
# ---------------------------------------------------------------------------


def test_bronze_prune_removes_run_dir_and_manifest_files(profile_with_runs):
    removed = prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=6)
    )
    assert len(removed) == 3
    assert all(isinstance(r, PrunedRun) for r in removed)
    assert removed[0].profile_id == "adrd"

    cfg = profile_with_runs.config
    kept = sorted(p.name for p in (cfg.paths.bronze_api_responses).iterdir())
    assert kept == ["run_id=20260904T000000Z_run00000003"]


def test_snapshot_prune_removes_silver_and_manifest_together(profile_with_runs):
    # 4 runs, snapshot depth 2: silver keeps the 2 newest. Bronze depth 1 also
    # drops the 3rd-newest run's raw pages, so 3 runs are touched in total.
    removed = prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2)
    )
    assert len(removed) == 3
    cfg = profile_with_runs.config
    assert sorted(p.stem for p in (cfg.paths.silver / "silver_trials").iterdir()) == [
        "run_id=20260903T000000Z_run00000002",
        "run_id=20260904T000000Z_run00000003",
    ]
    # The manifests dir is part of the snapshot record: a run whose silver is
    # gone loses its manifest_*.json and its summary_* files with it.
    manifests = sorted(p.name for p in cfg.paths.bronze_manifests.iterdir())
    assert all("20260903" in m or "20260904" in m for m in manifests), manifests
    # The underscore-prefixed silver dirs are reports, not entities: the
    # directories survive, their per-run files follow the snapshot horizon.
    assert (cfg.paths.silver / "_profiles").is_dir()
    assert (cfg.paths.silver / "_transform_stats").is_dir()
    assert sorted(p.name for p in (cfg.paths.silver / "_profiles").iterdir()) == [
        "profile_20260903T000000Z_run00000002.json",
        "profile_20260904T000000Z_run00000003.json",
    ]
    assert sorted(p.name for p in (cfg.paths.silver / "_transform_stats").iterdir()) == [
        "run_id=20260903T000000Z_run00000002.json",
        "run_id=20260904T000000Z_run00000003.json",
    ]


def test_the_manifest_index_follows_the_snapshot_horizon(profile_with_runs):
    """``load_manifests`` is how prune_profile knows which runs exist, and silver
    is bounded by snapshot depth. If a bronze prune deleted the manifests of runs
    whose silver survives, the next prune would see a single run and could never
    bound silver again — it would grow one run per week forever."""
    cfg = profile_with_runs.config
    prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=6)
    )
    assert len(list(cfg.paths.bronze_manifests.glob("manifest_*.json"))) == 4

    # A weekly run lands, then the snapshot horizon bites on the fifth one.
    _mk_run(cfg, "20260905T000000Z_run00000004")
    prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2)
    )
    assert sorted(p.stem for p in (cfg.paths.silver / "silver_trials").iterdir()) == [
        "run_id=20260904T000000Z_run00000003",
        "run_id=20260905T000000Z_run00000004",
    ]
    assert len(list(cfg.paths.bronze_manifests.glob("manifest_*.json"))) == 2


def test_failed_runs_are_never_pruned_candidates(tmp_path, monkeypatch):
    """A partial/failed run is the forensic record of a bad ingest."""
    from src.config import get_config
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    get_config.cache_clear()
    _temp_config_tree(tmp_path)
    profile = load_profile(ADRD_PROFILE_YAML)
    cfg = profile.config
    _mk_run(cfg, "20260901T000000Z_old00000", status="failed")
    _mk_run(cfg, "20260902T000000Z_old10000", status="success")
    _mk_run(cfg, "20260903T000000Z_old20000", status="success")

    prune_profile(profile, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=6))
    assert (cfg.paths.bronze_api_responses / "run_id=20260901T000000Z_old00000").is_dir()
    assert not (cfg.paths.bronze_api_responses / "run_id=20260902T000000Z_old10000").is_dir()


def test_bronze_deeper_than_snapshots_is_refused(profile_with_runs):
    """`bronze_runs_to_keep > snapshot_runs_to_keep` strands bytes: the runs
    between the two horizons lose the manifest that is the prune's only index, so
    their page directories are invisible to every later prune. The guard used to
    refuse the opposite, harmless direction (snapshot deeper than bronze — that is
    what the shipped 1/6 is); this asserts the reversal in both directions."""
    with pytest.raises(RetentionError, match="bronze_runs_to_keep.*exceeds"):
        prune_profile(
            profile_with_runs, RetentionConfig(bronze_runs_to_keep=8, snapshot_runs_to_keep=1)
        )

    # The safe direction — snapshots deeper than bronze — must not raise. It is
    # what every shipped config does.
    prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=8)
    )


def test_a_zero_horizon_is_refused_by_either_name(profile_with_runs):
    """A horizon of 0 is not "keep nothing", it is "delete everything":
    `runs_to_prune` only refuses a *negative* keep, so 0 hands back every success
    run the profile has — including the newest one the warehouse is reading. Both
    sentences in `config/project_config.yml` and `docs/OPERATIONS.md` advertise
    this refusal, so it must exist for each horizon independently.
    """
    # Each arm matches the zero guard's own wording. On (1, 0) the coherence
    # guard also refuses, but for the wrong reason — stranding, not wiping the
    # current run — so a loose match would pass with the zero guard absent.
    with pytest.raises(RetentionError, match="bronze_runs_to_keep = 0"):
        prune_profile(
            profile_with_runs, RetentionConfig(bronze_runs_to_keep=0, snapshot_runs_to_keep=3)
        )

    with pytest.raises(RetentionError, match="snapshot_runs_to_keep = 0"):
        prune_profile(
            profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=0)
        )

    # Both at once is still one refusal, and it names both halves.
    with pytest.raises(RetentionError) as both:
        prune_profile(
            profile_with_runs, RetentionConfig(bronze_runs_to_keep=0, snapshot_runs_to_keep=0)
        )
    message = str(both.value)
    assert "bronze_runs_to_keep" in message and "snapshot_runs_to_keep" in message

    # The widening half: a depth-1 bronze horizon is legitimate (it is what every
    # shipped profile sets) and must not be caught by the zero check.
    prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=3)
    )


def test_a_negative_horizon_is_refused_naming_its_key(profile_with_runs):
    """`-1` is one keystroke from the `0` the guard above refuses.

    It cannot delete anything today: `runs_to_prune` rejects a negative keep, and
    both victim lists are computed before the first unlink. But that is an
    accident of call order, and the message it produces — "keep must be >= 0,
    got -1" — names neither the profile nor the config key, so an operator with
    two profiles and a typo in one yml cannot tell which file to fix. Refusing it
    at the same front door as 0 makes the protection a property of the guard
    rather than of the line numbers.
    """
    cfg = profile_with_runs.config

    with pytest.raises(RetentionError, match="retention.bronze_runs_to_keep = -1"):
        prune_profile(
            profile_with_runs, RetentionConfig(bronze_runs_to_keep=-1, snapshot_runs_to_keep=3)
        )

    # bronze=1 over snapshot=-1 would otherwise be answered by the coherence
    # guard's "lower bronze to at or below the snapshot depth" — advice that sends
    # the operator deeper into the hole.
    with pytest.raises(RetentionError, match="retention.snapshot_runs_to_keep = -1"):
        prune_profile(
            profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=-1)
        )

    assert sorted(p.name for p in cfg.paths.bronze_api_responses.iterdir()) == [
        f"run_id=2026090{i}T000000Z_run{i - 1:08d}" for i in (1, 2, 3, 4)
    ]
    assert len(list(cfg.paths.bronze_manifests.glob("manifest_*.json"))) == 4


def test_the_zero_refusal_happens_before_anything_is_deleted(profile_with_runs):
    """The point of refusing is that the tree is still there afterwards, so an
    operator who set 0 by mistake can fix the config and re-run. If the check ever
    moves below the deletion loop, this fails while the suite stays green."""
    cfg = profile_with_runs.config
    for horizon in (
        RetentionConfig(bronze_runs_to_keep=0, snapshot_runs_to_keep=3),
        RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=0),
    ):
        with pytest.raises(RetentionError):
            prune_profile(profile_with_runs, horizon)

    assert sorted(p.name for p in cfg.paths.bronze_api_responses.iterdir()) == [
        f"run_id=2026090{i}T000000Z_run{i - 1:08d}" for i in (1, 2, 3, 4)
    ]
    assert len(list((cfg.paths.silver / "silver_trials").iterdir())) == 4
    assert len(list(cfg.paths.bronze_manifests.glob("manifest_*.json"))) == 4


def test_an_ingest_only_profile_honors_its_bronze_horizon(tmp_path, monkeypatch):
    """An `ingest_only` profile has no silver — never had, never will — so the
    missing-silver guard is skipped for it and `bronze_runs_to_keep` is what
    bounds its raw pages. Reverses the earlier assertion, which let the guard
    collapse full_catalog's bronze depth to the snapshot depth and left ~6 runs of
    a whole-registry pull on a 1 GB volume."""
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    ingest_only_yaml = tmp_path / "config/profiles/ingest_only_test.yml"
    ingest_only_yaml.parent.mkdir(parents=True, exist_ok=True)
    ingest_only_yaml.write_text(MINIMAL_RETENTION_YAML)
    profile = load_profile(ingest_only_yaml)
    assert profile.ingest_only
    cfg = profile.config
    assert not cfg.paths.silver.exists()
    for i in range(3):
        _mk_run(cfg, f"2026090{i + 1}T000000Z_run{i:08d}", with_silver=False)

    removed = prune_profile(
        profile, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2)
    )
    # Bronze depth 1: both older page directories go, including the one the
    # snapshot horizon keeps a manifest for. Nothing is unrecoverable — there is
    # no transform for this profile to re-derive anything.
    assert {r.run_id for r in removed} == {
        "20260901T000000Z_run00000000",
        "20260902T000000Z_run00000001",
    }
    assert not (cfg.paths.bronze_api_responses / "run_id=20260901T000000Z_run00000000").exists()
    assert not (cfg.paths.bronze_api_responses / "run_id=20260902T000000Z_run00000001").exists()
    assert (cfg.paths.bronze_api_responses / "run_id=20260903T000000Z_run00000002").is_dir()
    # The two horizons stay independent: the manifest of the run inside the
    # snapshot depth survives, so the prune can still see it next week.
    manifests = sorted(p.name for p in cfg.paths.bronze_manifests.glob("manifest_*.json"))
    assert manifests == [
        "manifest_20260902T000000Z_run00000001.json",
        "manifest_20260903T000000Z_run00000002.json",
    ]


def test_a_refreshable_profile_keeps_bronze_while_its_silver_is_missing(tmp_path, monkeypatch):
    """The other half of the ruling: for a profile that does have a transform, a
    run whose silver was never built must keep its bronze, or the run becomes
    unrecoverable — so its pages are pruned only where the snapshot horizon prunes
    too."""
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    profile = load_profile(ADRD_PROFILE_YAML)
    assert not profile.ingest_only
    cfg = profile.config
    for i in range(3):
        _mk_run(cfg, f"2026090{i + 1}T000000Z_run{i:08d}", with_silver=False)

    removed = prune_profile(
        profile, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2)
    )
    assert {r.run_id for r in removed} == {"20260901T000000Z_run00000000"}
    assert (cfg.paths.bronze_api_responses / "run_id=20260902T000000Z_run00000001").is_dir()
    assert (cfg.paths.bronze_api_responses / "run_id=20260903T000000Z_run00000002").is_dir()


# ---------------------------------------------------------------------------
# What retention must never touch
# ---------------------------------------------------------------------------


def test_quarantine_is_untouched(profile_with_runs):
    cfg = profile_with_runs.config
    qdir = cfg.paths.quarantine
    qdir.mkdir(parents=True, exist_ok=True)
    victim = qdir / "quarantine_20260901T000000Z_run00000000.json"
    victim.write_text("[]", encoding="utf-8")
    prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2)
    )
    assert victim.exists()


def test_schema_baseline_and_drift_reports_survive(profile_with_runs):
    """_schema_baseline.json lives in bronze_api_responses.parent and must never
    match a prune pattern."""
    cfg = profile_with_runs.config
    baseline = cfg.paths.bronze_api_responses.parent / "_schema_baseline.json"
    baseline.write_text("{}", encoding="utf-8")
    prune_profile(
        profile_with_runs, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=6)
    )
    assert baseline.exists()


def test_a_manifest_cannot_name_a_target_outside_its_run_dir(tmp_path, monkeypatch):
    """``ingestion_run_id`` is read out of manifest JSON and used to build every
    deletion path, so a corrupt or hostile value must be refused, not joined.

    ``bronze_api_responses / "run_id=../../"`` resolves back to
    ``bronze_api_responses`` itself once a directory literally named ``run_id=..``
    exists — one manifest line could otherwise rmtree a profile's whole page tree.
    """
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    profile = load_profile(ADRD_PROFILE_YAML)
    cfg = profile.config
    _mk_run(cfg, "20260901T000000Z_run00000000")
    _mk_run(cfg, "20260902T000000Z_run00000001")
    (cfg.paths.bronze_api_responses / "run_id=..").mkdir()

    hostile = IngestionManifest(
        ingestion_run_id="../../",
        query_hash="hashdeadbeef",
        endpoint="https://clinicaltrials.gov/api/v2/studies",
        params={},
        status="success",
        started_at_utc=utc_now(),
        ended_at_utc=utc_now(),
    )
    (cfg.paths.bronze_manifests / "manifest_hostile.json").write_text(
        hostile.model_dump_json(), encoding="utf-8"
    )

    removed = prune_profile(
        profile, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2)
    )
    assert [r.run_id for r in removed] == ["20260901T000000Z_run00000000"]
    assert cfg.paths.bronze_api_responses.is_dir()
    assert (cfg.paths.bronze_api_responses / "run_id=..").is_dir()
    for entry in removed:
        for path in entry.removed:
            assert path.is_relative_to(cfg.paths.bronze_api_responses) or path.is_relative_to(
                cfg.paths.bronze_manifests
            )


def test_the_deletion_layer_refuses_anything_outside_the_profile_roots(profile_with_runs):
    """The containment check in `_remove` is the last line of defence, so it is
    tested directly with paths the code above it must never produce: a root's own
    parent, another profile's page tree, and a path outside the data tree.

    ``silver`` is shared by every profile, so what keeps a prune inside one profile
    is that its candidates are named by that profile's own manifests — this layer
    is what stops a bug above it from becoming a cross-profile deletion.
    """
    from src.utils.retention import _remove

    cfg = profile_with_runs.config
    legit = cfg.paths.bronze_api_responses / "run_id=20260901T000000Z_run00000000"
    assert (legit / "page=00001.json").is_file()  # the fixture's populated run dir
    out_of_roots = [
        cfg.paths.bronze_api_responses.parent,
        cfg.paths.bronze_api_responses.parent.parent / "full_catalog" / "api_responses",
        cfg.paths.bronze_api_responses.parents[2] / "outside",
    ]
    for path in out_of_roots:
        path.mkdir(parents=True, exist_ok=True)

    deleted = _remove(cfg.paths, [legit, *out_of_roots], profile_with_runs, "run")
    assert deleted == [legit]
    assert not legit.exists()
    assert all(path.is_dir() for path in out_of_roots)


def test_pruning_one_profile_leaves_another_profile_silver_alone(tmp_path, monkeypatch):
    """The shared silver paths give every refreshable profile the *same* silver
    root, and a silver file is named by run id alone — nothing in the path says
    which profile owns it. This is the test that states the property out loud:
    a profile's candidates come from its own manifests, so an adrd prune cannot
    eat the oncology history it shares a directory with.
    """
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    adrd = load_profile(ADRD_PROFILE_YAML)
    nsclc = load_profile(ONCOLOGY_PROFILE_YAML)
    assert adrd.config.paths.silver == nsclc.config.paths.silver, "silver is shared by design"
    for i in range(4):
        _mk_run(adrd.config, f"2026090{i + 1}T000000Z_adrd000{i}")
        _mk_run(nsclc.config, f"2026090{i + 1}T000000Z_onc000{i}")

    prune_profile(adrd, RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2))

    trials = sorted(p.name for p in (adrd.config.paths.silver / "silver_trials").iterdir())
    assert [t for t in trials if "_onc" in t] == [
        f"run_id=2026090{i}T000000Z_onc000{i - 1}.parquet" for i in (1, 2, 3, 4)
    ]
    assert [t for t in trials if "_adrd" in t] == [
        "run_id=20260903T000000Z_adrd0002.parquet",
        "run_id=20260904T000000Z_adrd0003.parquet",
    ]
    reports = sorted(p.name for p in (adrd.config.paths.silver / "_profiles").iterdir())
    assert len([r for r in reports if "_onc" in r]) == 4
    # Each profile's own bronze/manifest tree is likewise untouched by the other.
    assert len(list(nsclc.config.paths.bronze_manifests.glob("manifest_*.json"))) == 4


def test_dry_run_names_the_paths_and_deletes_nothing(profile_with_runs):
    cfg = profile_with_runs.config
    removed = prune_profile(
        profile_with_runs,
        RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=2),
        dry_run=True,
    )
    assert len(removed) == 3
    assert removed[0].removed
    assert all((cfg.paths.bronze_api_responses / f"run_id={r.run_id}").is_dir() for r in removed)
    assert len(list((cfg.paths.silver / "silver_trials").iterdir())) == 4


# ---------------------------------------------------------------------------
# prune_all / config plumbing
# ---------------------------------------------------------------------------


class _FakeRegistry:
    def __init__(self, profiles: list) -> None:
        self._profiles = profiles

    def all(self) -> list:
        return list(self._profiles)


def test_prune_all_reaches_every_profile_including_ingest_only(tmp_path, monkeypatch):
    """prune_all must reach every profile in registry.all(), including ingest_only
    profiles that opt out of the refreshable loop."""
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    adrd = load_profile(ADRD_PROFILE_YAML)
    ingest_only_yaml = tmp_path / "config/profiles/test_ingest_only.yml"
    replacement = "bronze_runs_to_keep: 1\n  snapshot_runs_to_keep: 3"
    ingest_only_yaml.write_text(
        MINIMAL_RETENTION_YAML.replace("bronze_runs_to_keep: 3", replacement)
    )
    catalog = load_profile(ingest_only_yaml)
    assert catalog.ingest_only
    for i in range(2):
        _mk_run(adrd.config, f"2026090{i + 1}T000000Z_run{i:08d}")
    # Past the *bronze* depth, and there is no silver anywhere: only the
    # ingest_only exemption on the missing-silver guard can act on these.
    for i in range(8):
        _mk_run(catalog.config, f"2026091{i}T000000Z_run{i:08d}", with_silver=False)

    removed = prune_all(_FakeRegistry([adrd, catalog]))
    assert {r.profile_id for r in removed} == {"adrd", "test_ind"}
    pages = sorted(p.name for p in catalog.config.paths.bronze_api_responses.iterdir())
    assert pages == ["run_id=20260917T000000Z_run00000007"], "bronze_runs_to_keep must bite"
    # The snapshot horizon is untouched by that: a full horizon of runs still
    # has an index. Read from the config rather than hardcoded, because
    # the horizon is a volume measurement and moves with it (3 since
    # 2026-09-07 — docs/OPERATIONS.md); what may not move is that it runs
    # deeper than bronze, which is the independence this test exists for.
    horizon = catalog.config.retention.snapshot_runs_to_keep
    assert horizon > catalog.config.retention.bronze_runs_to_keep
    assert len(list(catalog.config.paths.bronze_manifests.glob("manifest_*.json"))) == horizon


class _PresetRegistry(_FakeRegistry):
    def __init__(self, profiles: list, presets: list) -> None:
        super().__init__(profiles)
        self._presets = presets

    def refreshable(self) -> list:
        return list(self._presets)


def _registry_with_derivations(tmp_path, monkeypatch, derived_from: list[int], *, silver=False):
    """Three registry runs (own silver only with `silver`) and an adrd preset that derived
    from `derived_from`; returns (registry, registry-wide profile)."""
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    adrd = load_profile(ADRD_PROFILE_YAML)
    catalog = load_profile(FULL_CATALOG_PROFILE_YAML)
    registry_ids = [f"2026090{i}T000000Z_reg{i:08d}" for i in range(1, 4)]
    for run_id in registry_ids:
        _mk_run(catalog.config, run_id, with_silver=silver)
    for n, source in enumerate(derived_from):
        derived_id = f"2026091{n}T000000Z_pre{n:08d}"
        _mk_run(adrd.config, derived_id)
        manifest_path = adrd.config.paths.bronze_manifests / f"manifest_{derived_id}.json"
        manifest = IngestionManifest.model_validate_json(manifest_path.read_text())
        write_manifest(
            adrd.config.paths.bronze_manifests,
            manifest.model_copy(update={"source_run_id": registry_ids[source]}),
        )
    return _PresetRegistry([adrd, catalog], [adrd]), catalog


def test_registry_pages_are_pruned_once_every_preset_derived_from_them(tmp_path, monkeypatch):
    """Without this the silver-absent guard kept a registry run's ~5 GB of pages
    for the snapshot depth (3 runs) instead of 1."""
    registry, catalog = _registry_with_derivations(tmp_path, monkeypatch, derived_from=[0, 1, 2])

    prune_all(registry)

    pages = sorted(p.name for p in catalog.config.paths.bronze_api_responses.iterdir())
    assert pages == ["run_id=20260903T000000Z_reg00000003"]
    assert len(list(catalog.config.paths.bronze_manifests.glob("manifest_*.json"))) == 3


@pytest.mark.parametrize("silver", [False, True])
def test_registry_pages_stay_until_every_preset_derived_from_them(tmp_path, monkeypatch, silver):
    """Run 2 was never derived: pruning its pages would make it unrecoverable, and
    the registry's own silver does not change that."""
    registry, catalog = _registry_with_derivations(
        tmp_path, monkeypatch, derived_from=[0], silver=silver
    )

    prune_all(registry)

    pages = sorted(p.name for p in catalog.config.paths.bronze_api_responses.iterdir())
    assert pages == [
        "run_id=20260902T000000Z_reg00000002",
        "run_id=20260903T000000Z_reg00000003",
    ]


def test_prune_all_refuses_an_empty_registry(tmp_path, monkeypatch):
    """Same posture as orchestrate and init-data-dirs: an empty registry is a
    mis-mounted config/profiles/, not a prune that landed."""
    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    with pytest.raises(RetentionError, match="no profiles"):
        prune_all(_FakeRegistry([]))


def test_prune_all_continues_after_a_non_retention_failure(tmp_path, monkeypatch):
    """A broken tree on one profile must not stop the others from being pruned."""
    import src.utils.retention as retention
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    adrd = load_profile(ADRD_PROFILE_YAML)
    catalog = load_profile(FULL_CATALOG_PROFILE_YAML)
    for i in range(2):
        _mk_run(adrd.config, f"2026090{i + 1}T000000Z_run{i:08d}")
        _mk_run(catalog.config, f"2026090{i + 1}T000000Z_run{i:08d}")

    real = retention.prune_profile

    def flaky(profile, *args, **kwargs):  # type: ignore[no-untyped-def]
        if profile.profile_id == "full_catalog":
            raise OSError("simulated I/O failure")
        return real(profile, *args, **kwargs)

    monkeypatch.setattr(retention, "prune_profile", flaky)
    removed = prune_all(_FakeRegistry([adrd, catalog]))
    assert {r.profile_id for r in removed} == {"adrd"}


def test_prune_all_propagates_a_retention_refusal(tmp_path, monkeypatch):
    """An incoherent horizon is not a per-profile detail to log and move on: it
    has to reach the caller, which exits non-zero."""
    import src.utils.retention as retention
    from src.profiles import load_profile

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    adrd = load_profile(ADRD_PROFILE_YAML)
    catalog = load_profile(FULL_CATALOG_PROFILE_YAML)

    real = retention.prune_profile

    def incoherent(profile, *args, **kwargs):  # type: ignore[no-untyped-def]
        if profile.profile_id == "full_catalog":
            raise RetentionError("incoherent retention")
        return real(profile, *args, **kwargs)

    monkeypatch.setattr(retention, "prune_profile", incoherent)
    with pytest.raises(RetentionError, match="incoherent"):
        prune_all(_FakeRegistry([adrd, catalog]))


def test_profile_yaml_retention_is_parsed(project_root_tmp: Path) -> None:
    """Every profile YAML carries a retention block; if the profile loader
    ignored it those blocks would be decoration."""
    from src.profiles import SharedPaths, load_profile

    root = project_root_tmp
    profile_yaml = root / "config/profiles/test_ind.yml"
    profile_yaml.parent.mkdir(parents=True, exist_ok=True)
    profile_yaml.write_text(MINIMAL_RETENTION_YAML, encoding="utf-8")
    shared = SharedPaths(
        silver=root / "data/silver",
        gold=root / "data/gold",
        duckdb=root / "data/warehouse/x.duckdb",
    )
    profile = load_profile(profile_yaml, shared=shared)
    assert profile.config.retention.bronze_runs_to_keep == 3
    assert profile.config.retention.snapshot_runs_to_keep == 4


def test_retention_config_defaults_when_absent(project_root_tmp: Path) -> None:
    from src.config import load_config

    cfg = load_config()
    assert cfg.retention.bronze_runs_to_keep == 1
    assert cfg.retention.snapshot_runs_to_keep == 3
    # A config with no `retention:` block falls back to the same horizon. It has
    # to: 3 is the value the 1 GB volume measurement allowed (docs/OPERATIONS.md,
    # 2026-09-07, commit 78c2050), so a looser fallback would restore a horizon
    # whose refresh peak fills the volume.
    assert RetentionConfig().snapshot_runs_to_keep == 3
    assert RetentionConfig.from_raw(None) == RetentionConfig()


def test_shipped_configs_agree_on_the_horizon() -> None:
    """One knob, no special cases: the deploy docs and the volume budget both
    assume adrd, oncology_nsclc, full_catalog and the default config say the
    same thing (and that the horizon is one the guard will accept)."""
    from src.config import load_config
    from src.profiles import load_profile

    expected = RetentionConfig(bronze_runs_to_keep=1, snapshot_runs_to_keep=3)
    assert load_config().retention == expected, "config/project_config.yml"
    for yml in sorted((REPO_ROOT / "config/profiles").glob("*.yml")):
        assert load_profile(yml).config.retention == expected, yml.name
    assert expected.bronze_runs_to_keep <= expected.snapshot_runs_to_keep, (
        "bronze deeper than the snapshot depth is the ordering prune's coherence "
        "guard refuses, so the shipped horizon must not be inside it"
    )


def test_shipped_horizon_discloses_its_trend_consequence() -> None:
    """The retention horizon is also the length of the Geography Trends series, so
    lowering it must not be allowed to silently drop the disclosure of what it
    costs. `kill_timeout` got a two-sided guard; this is the same guard for the
    knob with the harder consequence.

    The shipped cadence is 7 days (`entrypoint.sh`'s
    ``CTI_REFRESH_INTERVAL_SECONDS:-604800`` default), so ``N`` weekly snapshots
    retain a span of ``(N - 1) * 7`` days. When that span can fall inside a single
    calendar month (<= 31 days — the longest month) the 3-month growth KPI goes
    null on part of the year, and docs/OPERATIONS.md must carry the dated
    measurement for it. Raise the horizon to 6 (a 35-day span, always two months)
    and the sentence stops being required.

    The required wording is derived from the computed span, not a fixed literal:
    the doc has to name ``f"{span_days}-day span"``. A hard-coded ``"197 of 365"``
    let a longer cadence (which still keeps the span inside a month, e.g. a 20-day
    span) satisfy the guard with a stale sentence, and let a cadence change slip
    the disclosure — tying it to ``span_days`` closes both.
    """
    from src.config import load_config

    entrypoint = (REPO_ROOT / "entrypoint.sh").read_text(encoding="utf-8")
    cadence_seconds = re.search(r"CTI_REFRESH_INTERVAL_SECONDS:-(\d+)", entrypoint)
    assert cadence_seconds is not None, "entrypoint.sh: no refresh-interval default to read"
    cadence_days = int(cadence_seconds.group(1)) // 86400
    horizon = load_config().retention.snapshot_runs_to_keep
    span_days = (horizon - 1) * cadence_days
    if span_days > 31:
        return  # a span longer than any calendar month always shows two months
    doc = (REPO_ROOT / "docs/OPERATIONS.md").read_text(encoding="utf-8")
    required_wording = f"{span_days}-day span"
    assert required_wording in doc, (
        f"docs/OPERATIONS.md must disclose that the {span_days}-day span "
        f"(shipped horizon {horizon} x {cadence_days}-day cadence) can sit inside one "
        "calendar month, which nulls recruiting_growth_3m on the Geography Trends page; "
        f"the required wording is the computed {required_wording!r}, so a cadence change "
        "can neither delete the disclosure nor leave the previous span's sentence behind"
    )


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_parser_prune_data_is_dry_run_opt_in():
    from src.cli import build_parser

    args = build_parser().parse_args(["prune-data"])
    assert args.command == "prune-data"
    assert args.dry_run is False
    assert build_parser().parse_args(["prune-data", "--dry-run"]).dry_run is True


def test_cli_prune_data_deletes_inside_the_temp_root_only(tmp_path, monkeypatch):
    """End-to-end through ``python -m src.cli prune-data``: the horizon comes
    from config/profiles/adrd.yml and every removed path is inside tmp_path.

    This is the only test in the suite that runs a real (non-dry) prune, so its
    safety is stated in the test body rather than left to global cache state: the
    root the modules compute is asserted to *be* the temp root, and the registry
    ``prune_all`` falls back to is replaced with one built here, holding profiles
    whose deletion roots were checked to sit inside that temp tree. A cached
    singleton from an earlier test module therefore cannot contribute a profile
    pointing at the repo's ``data/``.
    """
    from src.cli import main
    from src.profiles import load_profile
    from src.utils.paths import project_root
    from src.utils.retention import _retention_roots

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    _temp_config_tree(tmp_path)
    adrd = load_profile(ADRD_PROFILE_YAML)
    for i in range(2):
        _mk_run(adrd.config, f"2026090{i + 1}T000000Z_run{i:08d}")

    root = project_root()
    assert root == tmp_path.resolve(), "the prune must not be looking at the real data tree"
    for path in _retention_roots(adrd.config.paths):
        assert path.is_relative_to(root), path
    monkeypatch.setattr("src.profiles.get_registry", lambda: _FakeRegistry([adrd]))

    assert main(["prune-data"]) == 0
    pages = adrd.config.paths.bronze_api_responses
    assert not (pages / "run_id=20260901T000000Z_run00000000").exists()
    assert (pages / "run_id=20260902T000000Z_run00000001").is_dir()


def test_cli_prune_data_reports_a_refusal_as_failure(tmp_path, monkeypatch):
    """A retention block the coherence guard refuses — bronze deeper than the
    snapshot horizon, which strands raw pages — must exit non-zero, not print
    '0 run(s) removed' and let `make pipeline` call it a success."""
    from src.cli import main

    monkeypatch.setenv("CTI_PROJECT_ROOT", str(tmp_path))
    config_dir = _temp_config_tree(tmp_path)
    adrd = config_dir / "profiles/adrd.yml"
    text, hits = re.subn(
        r"(bronze_runs_to_keep:\s*)\d+",
        r"\g<1>40",
        adrd.read_text(encoding="utf-8"),
    )
    assert hits == 1
    adrd.write_text(text, encoding="utf-8")

    assert main(["prune-data", "--dry-run"]) == 1
