#!/usr/bin/python3.12
"""Nightly pg_dump of the bot's database to S3. Bucket lifecycle keeps 14 days.

Dumps as the postgres superuser over the local socket. The bot's own role is subject
to row-level security, so a dump taken with it would refuse to run.
"""
import datetime
import os
import subprocess

import boto3

REGION = "eu-central-1"
BUCKET = os.environ["BACKUP_BUCKET"]


def main():
    dump = subprocess.run(
        ["sudo", "-n", "-u", "postgres", "pg_dump", "-Fc", "--no-owner", "--no-acl", "postgres"],
        capture_output=True, check=True, cwd="/",
    ).stdout
    key = f"daily/wordle_{datetime.datetime.now(datetime.timezone.utc):%Y%m%d_%H%M}.dump"
    boto3.client("s3", region_name=REGION).put_object(Bucket=BUCKET, Key=key, Body=dump)
    print(f"backup ok: s3://{BUCKET}/{key} ({len(dump)} bytes)")


if __name__ == "__main__":
    main()
