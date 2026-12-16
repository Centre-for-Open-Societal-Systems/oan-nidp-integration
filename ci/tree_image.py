#!/usr/bin/env python3
"""Tie each published image to the source tree it was built from, so staging runs exactly what dev ran.

  tree_image.py tag <image tag>   develop, after the push: add the ECR tag tree-<git tree hash of HEAD> to the
                                  image <image tag> (the same digest; nothing is pushed again).
  tree_image.py find              staging: print "<develop tag> <digest>" of the image tagged tree-<tree of HEAD>,
                                  or fail when develop never built this tree.

A merge commit from develop into staging has the same tree as the develop commit it merges, so staging finds the
image develop built from it. Tags are immutable: when the tree was already tagged by an earlier build of the same
tree, that tag is kept (same source). Env: AWS_REGION, ECR_REPOSITORY and AWS credentials (Jenkins aws-ecr-creds).
"""
import json
import os
import re
import subprocess
import sys

MEDIA_TYPES = [
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
]
DEVELOP_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+.*-develop\.([0-9]+)")


def git_tree():
    tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], check=True, capture_output=True, text=True).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        sys.exit(f"Could not read the source tree of HEAD: {tree!r}")
    return tree


def aws(*args):
    return subprocess.run(["aws", "ecr", *args, "--region", os.environ["AWS_REGION"],
                           "--repository-name", os.environ["ECR_REPOSITORY"], "--output", "json"],
                          capture_output=True, text=True)


def tag(image_tag):
    tree_tag = "tree-" + git_tree()
    got = aws("batch-get-image", "--image-ids", f"imageTag={image_tag}", "--accepted-media-types", *MEDIA_TYPES)
    if got.returncode != 0:
        sys.exit(got.stderr.strip() or f"Could not read the image {image_tag}")
    images = json.loads(got.stdout).get("images") or []
    if not images:
        sys.exit(f"No image {image_tag} in {os.environ['ECR_REPOSITORY']}")
    image = images[0]
    digest = image["imageId"]["imageDigest"]
    args = ["put-image", "--image-tag", tree_tag, "--image-manifest", image["imageManifest"], "--image-digest", digest]
    if image.get("imageManifestMediaType"):
        args += ["--image-manifest-media-type", image["imageManifestMediaType"]]
    put = aws(*args)
    if put.returncode != 0:
        if "ImageAlreadyExistsException" in put.stderr or "ImageTagAlreadyExistsException" in put.stderr:
            print(f"{tree_tag} already exists (an earlier build of the same tree): kept; staging deploys that image")
            return
        sys.exit(put.stderr.strip() or f"Could not tag {image_tag} as {tree_tag}")
    print(f"tagged {image_tag} ({digest}) as {tree_tag}")


def find():
    tree = git_tree()
    got = aws("describe-images", "--image-ids", f"imageTag=tree-{tree}")
    if got.returncode != 0:
        if "ImageNotFoundException" in got.stderr:
            sys.exit(f"No image of this source tree (tree-{tree}) in {os.environ['ECR_REPOSITORY']}: develop has not "
                     "built it, or the image has expired. Merge develop into staging only after develop's build of the "
                     "same commit has finished, then re-run this build.")
        sys.exit(got.stderr.strip() or "Could not look up the image of this source tree")
    image = json.loads(got.stdout)["imageDetails"][0]
    builds = [(int(m.group(1)), t) for t in image.get("imageTags", []) if (m := DEVELOP_TAG.fullmatch(t))]
    if not builds:
        sys.exit(f"tree-{tree} has no <version>-develop.<build> tag: {image.get('imageTags')}")
    digest = image["imageDigest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        sys.exit(f"Unexpected image digest: {digest!r}")
    print(max(builds)[1], digest)


if __name__ == "__main__":
    if sys.argv[1:2] == ["tag"] and len(sys.argv) == 3:
        tag(sys.argv[2])
    elif sys.argv[1:] == ["find"]:
        find()
    else:
        sys.exit(__doc__)
