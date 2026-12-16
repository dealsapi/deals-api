"""Runs the Overture CLI's `download` with no request to the STAC host (2026-12-07, docs/DECISIONS.md "Overture
blocks without the CLI's STAC requests"). Not imported by the app: layers.overture_file runs it inside the CLI's own
environment, `uvx --from overturemaps@<pin> python -I overture_run.py --release R [--index FILE] -- download ...`.

Why: overturemaps 2.1.1 asks https://stac.overturemaps.org/catalog.json on every `download -r R` (the -r option's
check, cli.validate_release -> core.get_available_releases, no retry) and then the release's collections.parquet index
(core._download_stac_index) in every new process. layers runs one process per block, so each block cost two STAC
requests in a burst; on 12-07 the catalog answered 429 at the first uncached Spokane block. Here the release is the one
layers looked up itself (once a day, through thirdparty.request), and the index is the copy layers keeps per release
(`--index`, fetched once per release the same way). Without `--index`, layers passes `--no-stac`: the CLI reads the
data files' footers from the S3 bucket instead (more bytes, no STAC request). The STAC fetchers are replaced by ones
that raise, so nothing here can reach the STAC host whatever the CLI version does.
"""
import sys


def main(argv: list[str]) -> int:
    if "--" not in argv:
        print("usage: overture_run.py --release R [--index FILE] -- download ...", file=sys.stderr)
        return 2
    cut = argv.index("--")
    own, cli_args = argv[:cut], argv[cut + 1:]
    release, index = None, None
    for i, a in enumerate(own):
        if a == "--release" and i + 1 < len(own):
            release = own[i + 1]
        if a == "--index" and i + 1 < len(own):
            index = own[i + 1] or None
    if not release:
        print("overture_run: --release is required", file=sys.stderr)
        return 2
    from overturemaps import cli, core

    def no_stac(*_a, **_k):
        raise RuntimeError("overture_run: no STAC request from this process (layers fetches the index)")

    core._get_stac_catalog = no_stac
    core._download_stac_index = no_stac
    cli.get_available_releases = core.get_available_releases = lambda: ([release], release)
    cli.get_latest_release = core.get_latest_release = lambda: release
    if index:
        import pyarrow.parquet as pq
        try:
            core._cached_stac_indexes[release] = pq.read_table(index)
        except Exception as ex:  # noqa: BLE001 - layers drops the file and retries with --no-stac
            print(f"overture_run: index unreadable: {type(ex).__name__}", file=sys.stderr)
            return 3
    # one line per failure, never a traceback: thirdparty.run reads a bare 403 / 429 in the output as a refusal, and
    # a traceback's line numbers could look like one (review)
    try:
        cli.cli.main(args=cli_args, prog_name="overturemaps", standalone_mode=False)
    except SystemExit as ex:
        return ex.code if isinstance(ex.code, int) else (0 if ex.code is None else 1)
    except Exception as ex:  # noqa: BLE001
        print(f"overture_run: {type(ex).__name__}: {str(ex)[:300]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
