"""Shared repository-name validation for KAEP read paths.

This module contains shared repository locator and bounded search validation. Keeping
it separate prevents public projections from importing the authenticated Inbox
transport just to validate a locator.
"""
from __future__ import annotations

import re


REPOSITORY = re.compile(r"kinoko34077/[A-Za-z0-9_.-]+\Z")
TASK_REF = re.compile(r"kinoko34077/[A-Za-z0-9_.-]+#[1-9][0-9]*\Z")


# GitHub's one-page owner/Issue search limit, also bounds its optional offset.
SEARCH_PAGE_SIZE = 100


def valid_owner_repository_offset(value: object) -> bool:
    return type(value) is int and 0 <= value <= SEARCH_PAGE_SIZE
