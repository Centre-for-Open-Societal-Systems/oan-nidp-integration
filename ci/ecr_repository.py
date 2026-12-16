"""Create the ECR repository for this service's image if it is missing. Run by the develop pipeline (Jenkinsfile, Publish).

    python3 ci/ecr_repository.py ensure <repository>

A repository that exists is left alone. A missing one is created with the settings of the other eoan
repositories (as farmer-registry's ci/build/ecr_repository.py makes them): immutable tags, scan on push,
AES256 encryption and the tags owner=nidp-integration and naming=eoan-standard.

Needs the aws CLI with the pipeline's ECR credential. Standard library only. Exit codes: 0 exists or
created, 1 failure.
"""
import os
import subprocess
import sys

REGION = os.environ.get("AWS_REGION", "ap-south-1")
SETTINGS = ["--image-tag-mutability", "IMMUTABLE", "--image-scanning-configuration", "scanOnPush=true",
            "--encryption-configuration", "encryptionType=AES256",
            "--tags", "Key=owner,Value=nidp-integration", "Key=naming,Value=eoan-standard"]


class Missing(Exception):
    pass


def aws(args):
    """stdout of `aws ecr <args>`; Missing for a repository that does not exist."""
    result = subprocess.run(["aws", "ecr", "--region", REGION] + args, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True)
    if result.returncode:
        if "RepositoryNotFoundException" in result.stderr:
            raise Missing()
        raise RuntimeError("aws ecr %s failed: %s" % (args[0], result.stderr.strip().splitlines()[-1:] or ""))
    return result.stdout


def ensure(name, call=aws):
    """'exists' or 'created'."""
    try:
        call(["describe-repositories", "--repository-names", name, "--output", "json"])
        return "exists"
    except Missing:
        pass
    call(["create-repository", "--repository-name", name] + SETTINGS)
    return "created"


def main(argv):
    if len(argv) != 3 or argv[1] != "ensure":
        print("usage: ecr_repository.py ensure <repository>", file=sys.stderr)
        return 1
    try:
        print("%s: %s" % (argv[2], ensure(argv[2])))
        return 0
    except (RuntimeError, OSError) as error:
        print("FAIL: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
