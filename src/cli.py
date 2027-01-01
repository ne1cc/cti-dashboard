"""Command-line entry point: python -m src.cli <command>."""

import argparse
from pathlib import Path

from src.profiles import IndicationProfile, get_registry, normalize_profile_id
from src.utils.logging import setup_logging


def _positive_int(value: str) -> int:
    """argparse type so `--max-pages 0` doesn't silently fetch one page."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer >= 1") from None
    if n < 1:
        raise argparse.ArgumentTypeError("must be an integer >= 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser with all pipeline subcommands.

    Configures argument definitions and flags for the four core subcommands:
    ``ingest``, ``transform``, ``quality-report``, and ``orchestrate``.

    Returns:
        argparse.ArgumentParser: Configured argument parser for the pipeline CLI.
    """
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description=(
            "Clinical Trial Access & Recruitment Competition Intelligence pipeline. "
            "Public-registry-based planning signals only — not a recruitment forecast."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest = subparsers.add_parser(
        "ingest", help="Snapshot studies from ClinicalTrials.gov API v2 into bronze."
    )
    ingest.add_argument(
        "--condition",
        default=None,
        help='Condition query (default: query.cond from profile config, e.g. "Alzheimer Disease").',
    )
    ingest.add_argument(
        "--full-refresh",
        action="store_true",
        help="Force a new snapshot even if a recent completed run exists for this query.",
    )
    ingest.add_argument(
        "--incremental-refresh",
        action="store_true",
        help=(
            "Weekly refresh: fetch only studies with LastUpdatePostDate on or "
            "after the previous successful run (Essie date-range filter), then "
            "let transform upsert them by NCT ID. Requires a prior full snapshot."
        ),
    )
    ingest.add_argument(
        "--max-pages",
        type=_positive_int,
        default=None,
        help="Optional page cap for smoke tests (partial runs stay marked incomplete-by-cap).",
    )
    ingest.add_argument(
        "--profile",
        default="default",
        help=(
            "Indication profile ID from config/profiles/ (e.g. 'adrd', "
            "'oncology_nsclc'). 'default' resolves to the registry-wide "
            "full_catalog profile: a bare ingest snapshots the whole registry "
            "with no profile needed. Use 'orchestrate' to run every "
            "orchestrated profile in one command."
        ),
    )

    transform = subparsers.add_parser(
        "transform", help="Flatten bronze JSON runs into normalized silver Parquet entities."
    )
    transform.add_argument(
        "--run-id",
        default=None,
        help="Transform one specific run (default: all completed runs not yet transformed).",
    )
    transform.add_argument(
        "--force",
        action="store_true",
        help="Rebuild silver outputs even if they already exist.",
    )
    transform.add_argument(
        "--profile",
        default="default",
        help=(
            "Indication profile ID from config/profiles/ (e.g. 'adrd', "
            "'oncology_nsclc'). Legacy aliases 'default' and 'full-catalog' are "
            "accepted; 'default' resolves to the registry-wide full_catalog "
            "profile. ingest_only profiles are refused: they have no taxonomy."
        ),
    )

    quality = subparsers.add_parser(
        "quality-report",
        help=(
            "Build the Markdown data-quality report (reliability, reconciliation, "
            "drift). Exits 1 when a reconciliation check fails."
        ),
    )
    quality.add_argument(
        "--update-schema-baseline",
        action="store_true",
        help="Accept the latest run's structure as the new schema baseline.",
    )

    orchestrate = subparsers.add_parser(
        "orchestrate",
        help=(
            "Ingest the registry-wide run once, then derive each orchestrated "
            "indication profile (ingest_only: false, orchestrate: true) as a "
            "preset: its MeSH node(s) and default filters applied to that run. "
            "The first run is a full snapshot; later runs refresh incrementally."
        ),
    )
    orchestrate.add_argument(
        "--profile",
        default=None,
        help="Optional preset profile ID to derive just one (default: all active profiles).",
    )
    orchestrate.add_argument(
        "--full-refresh",
        action="store_true",
        help="Force a new full registry snapshot, ignoring incremental state.",
    )
    orchestrate.add_argument(
        "--max-pages",
        type=_positive_int,
        default=None,
        help="Optional page cap for the registry run (smoke test mode).",
    )

    subparsers.add_parser(
        "init-data-dirs",
        help=(
            "Create every bronze/silver/gold/warehouse/quarantine directory the "
            "discovered profiles need. Idempotent; prints one path per line."
        ),
    )

    prune = subparsers.add_parser(
        "prune-data",
        help="Delete run artifacts past the per-profile retention horizon.",
    )
    prune.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be removed without removing it.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute the pipeline CLI command specified by command-line arguments.

    Dispatches to the appropriate pipeline subroutines for ingestion, transformation,
    data quality reporting, or multi-profile orchestration based on parsed arguments.

    Args:
        argv: Command-line argument vector to parse. If None, arguments are read
            from sys.argv.

    Returns:
        int: Exit code (0 for success, non-zero for errors or failed runs).

    Raises:
        SystemExit: When invalid CLI arguments are provided to the parser.
    """
    args = build_parser().parse_args(argv)
    log = setup_logging()
    indication_profile: IndicationProfile | None = None

    if args.command == "ingest":
        from src.ingest.extract_studies import run_ingestion

        profile_id = normalize_profile_id(args.profile)

        try:
            registry = get_registry()
            indication_profile = registry.get(profile_id)
            manifest = run_ingestion(
                condition=args.condition,
                full_refresh=args.full_refresh,
                max_pages=args.max_pages,
                config=indication_profile,
                incremental_refresh=args.incremental_refresh,
            )
        except Exception as exc:
            log.error("Ingestion failed: {}", exc)
            return 1
        return 0 if manifest.status in ("success", "partial") else 1

    if args.command == "transform":
        from src.quality.profiling import profile_run
        from src.transform.build_silver_entities import run_transform

        try:
            indication_profile = get_registry().get(normalize_profile_id(args.profile))
        except KeyError as exc:
            log.error("Unknown profile: {}", exc)
            return 2
        if indication_profile.ingest_only:
            log.error(
                "Profile '{}' is ingest_only: bronze cannot be transformed into the "
                "shared silver tree. Use 'orchestrate' for the refreshable profiles.",
                indication_profile.profile_id,
            )
            return 2
        try:
            processed = run_transform(
                run_id=args.run_id, force=args.force, profile=indication_profile
            )
            for run_id in processed:
                profile_run(run_id, config=indication_profile.config)
        except Exception as exc:
            log.error("Transform failed: {}", exc)
            return 1
        return 0

    if args.command == "quality-report":
        from src.ingest.snapshot_manifest import load_manifests
        from src.quality.data_quality_report import build_report
        from src.quality.schema_drift import check_drift

        try:
            if args.update_schema_baseline:
                # One baseline per profile tree (src/quality/schema_drift.py:55). The
                # registry-wide run owns the pages; a preset's derived run has none.
                for indication_profile in [get_registry().registry_wide()]:
                    cfg = indication_profile.config
                    success = [
                        m
                        for m in load_manifests(cfg.paths.bronze_manifests)
                        if m.status == "success"
                    ]
                    if success:
                        latest = max(success, key=lambda m: m.ingestion_run_id)
                        check_drift(latest.ingestion_run_id, update_baseline=True, cfg=cfg)
            report = build_report()
        except Exception as exc:
            log.error("Quality report failed: {}", exc)
            return 1
        # The file is the artifact, this code is the gate. `make pipeline` ends
        # here and nothing else on that path arms the reconciliation checks, so
        # exiting 0 after counting failures is how a refresh that lost a whole
        # profile looked like a green container.
        if report.checks_failed:
            log.error(
                "Quality report: {}/{} reconciliation checks FAILED; see {}",
                report.checks_failed,
                report.checks_total - report.registry_checks_total,
                report.path,
            )
            return 1
        return 0

    if args.command == "orchestrate":
        from src.ingest.extract_studies import run_ingestion
        from src.quality.profiling import profile_run
        from src.transform.preset_runs import (
            derive_preset_runs,
            registry_run_is_incremental,
            transform_registry_run,
        )

        # One registry-wide run is the unit of ingest; each indication profile is
        # a preset derived from it (src/transform/preset_runs.py).
        registry = get_registry()
        registry_profile = registry.registry_wide()
        if args.profile:
            # Same contract as `transform` above: 2 = usage, 1 = data failure.
            # The registry-wide profile is refused as a preset: it is the run
            # itself, and orchestrate always ingests it. An ingest_only profile is
            # refused too: it has no silver to derive.
            try:
                presets = [registry.get(normalize_profile_id(args.profile))]
            except KeyError as exc:
                log.error("Unknown profile: {}", exc)
                return 2
            if presets[0].profile_id == registry_profile.profile_id:
                log.error(
                    "Profile '{}' is the registry-wide run orchestrate always ingests; "
                    "name an indication preset (or omit --profile for all of them).",
                    presets[0].profile_id,
                )
                return 2
            if presets[0].ingest_only:
                log.error(
                    "Profile '{}' is ingest_only: it can never be transformed into the "
                    "shared silver tree. Use 'orchestrate' without --profile for the refreshable "
                    "profiles.",
                    presets[0].profile_id,
                )
                return 2
        else:
            presets = registry.refreshable()
            if not presets:
                log.error("No refreshable profiles in the registry; refusing to report success.")
                return 1
        log.info(
            "Orchestrating the registry-wide run and {} preset(s): {}",
            len(presets),
            [p.profile_id for p in presets],
        )

        # 1. Ingest the registry once → a failed or page-capped pull stops here:
        # the registry and every preset would be built from missing pages.
        try:
            log.info("→ [{}] ingesting…", registry_profile.profile_id)
            manifest = run_ingestion(
                full_refresh=args.full_refresh,
                max_pages=args.max_pages,
                config=registry_profile,
                incremental_refresh=registry_run_is_incremental(
                    registry_profile, args.full_refresh
                ),
                require_silver=False,
            )
        except Exception as exc:
            log.error("[{}] failed: {}", registry_profile.profile_id, exc)
            return 1
        if manifest.status != "success":
            log.error(
                "[{}] ingestion ended {}: {}",
                registry_profile.profile_id,
                manifest.status,
                manifest.error,
            )
            return 1

        # 2. Build the registry's own silver, then derive each preset → one
        # failure must not cost the others their silver; the exit code reports it.
        failed: list[str] = []
        try:
            log.info("→ [{}] transforming the registry run…", registry_profile.profile_id)
            for run_id in transform_registry_run(registry_profile):
                profile_run(run_id, config=registry_profile.config)
        except Exception as exc:
            log.error("[{}] failed: {}", registry_profile.profile_id, exc)
            failed.append(registry_profile.profile_id)
        for preset in presets:
            pid = preset.profile_id
            try:
                log.info("→ [{}] deriving from the registry run…", pid)
                processed = derive_preset_runs(registry_profile, preset)
                for run_id in processed:
                    # The preset's own config, as `transform` does above: profiling
                    # looks the run's manifest up in that profile's bronze tree.
                    profile_run(run_id, config=preset.config)
                log.info("→ [{}] done ({} run(s) derived).", pid, len(processed))
            except Exception as exc:
                log.error("[{}] failed: {}", pid, exc)
                failed.append(pid)

        if failed:
            log.error("Orchestrate finished with errors on: {}", failed)
            return 1
        return 0

    if args.command == "init-data-dirs":
        from src.utils.paths import ensure_dir

        dirs: set[Path] = set()
        for indication_profile in get_registry().all():
            p = indication_profile.config.paths
            dirs.update(
                {
                    p.bronze_api_responses,
                    p.bronze_manifests,
                    p.quarantine,
                    p.silver,
                    p.gold,
                    p.duckdb.parent,
                }
            )
        if not dirs:
            log.error(
                "No profiles in the registry; refusing to report an empty data tree as success."
            )
            return 1
        for path in sorted(dirs):
            ensure_dir(path)
            print(path)
        return 0

    if args.command == "prune-data":
        from src.utils.retention import prune_all

        try:
            pruned = prune_all(dry_run=args.dry_run)
        except Exception as exc:
            log.error("Prune failed: {}", exc)
            return 1
        for entry in pruned:
            log.info(
                "[{}] pruned {} ({} path(s))",
                entry.profile_id,
                entry.run_id,
                len(entry.removed),
            )
        log.info("Prune complete: {} run(s) removed.", len(pruned))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
