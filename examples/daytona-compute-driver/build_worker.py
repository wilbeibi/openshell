"""Build the disposable amd64 worker image and print its Daytona ID."""

import argparse
import io
import tarfile
from pathlib import Path

from daytona import Daytona


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("region")
    args = parser.parse_args()
    context = io.BytesIO()
    with tarfile.open(fileobj=context, mode="w") as archive:
        for source in (Path(__file__).resolve().parent / "worker").iterdir():
            archive.add(source, arcname=source.name)
    images = Daytona().v2.images
    image = images.build_from_context(
        context.getvalue(),
        cpu_arch="amd64",
        region=args.region,
        idle_expiry_seconds=3600,
    )
    result = images.get(image.id, wait="ready", timeout=400)
    if result.status != "ready":
        raise RuntimeError(f"worker image {image.id} reached {result.status}")
    print(image.id)


if __name__ == "__main__":
    main()
