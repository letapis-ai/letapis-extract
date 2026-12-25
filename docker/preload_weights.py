"""Fill the weight volume before readiness is judged.

Warm-up through the readers' OWN construction (`pdf._get_std_converter`,
which builds and initializes the standard PDF pipeline): the HF hub cache
under HF_HOME ends up carrying exactly the artifacts this service's reads
demand, and a blocked egress to HF fails the deploy with the reason named —
instead of standing READY over refusals that surface only at the first
layered-PDF read.

Docling's own preload command — `docling-tools models download` — is not the
carrier here: it fills docling's artifacts layout (~/.cache/docling/models)
while the readers resolve weights from the HF hub cache, and its CLI
dependencies (typer/rich) are absent from the slim image. Reusing the
reader's constructor also keeps ONE list of what the pipeline needs: the
stage specs themselves, never a hand-copied set of repo ids that drifts.
"""

from __future__ import annotations

import sys


def main() -> int:
    try:
        from letapis_extract.readers import pdf

        # The private name is the point: this must warm the SAME converter the
        # first read builds, so the volume carries what reads will demand.
        pdf._get_std_converter()
    except Exception as exc:
        print(f"PRELOAD FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("weights ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())