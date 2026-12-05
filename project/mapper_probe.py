import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import devflow_mapped_read as mapper
from devflow_mapped_read.github_pages import RepositoryIssueQuery, iter_linked_pages
assert not (Path.cwd() / "devflow_mapped_read").exists(), "fixture cwd shadows shared package"
root = Path(os.environ["PYTHONPATH"]).resolve()
assert root.name == "devflow-source" and root.is_absolute()
assert Path(mapper.__file__).resolve() == root / "devflow_mapped_read" / "__init__.py", "mapper origin mismatch"
assert os.environ.get("PYTHONDONTWRITEBYTECODE") == "1"
assert not any(os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_TOKEN", "DEVFLOW_GITHUB_TOKEN"))
query = RepositoryIssueQuery("fixture/example", "issue", state="all", native_since="2026-12-03T00:00:00Z")
assert parse_qs(urlsplit(query.path(1)).query)["since"] == ["2026-12-03T00:00:00Z"]
assert mapper.parse_utc_timestamp("2026-12-03T00:00:00Z", seconds_only=True).year == 2026
def get_page(path):
    number = int(parse_qs(urlsplit(path).query)["page"][0])
    return ([number], 'rel="next"' if number == 1 else "")
assert [row for page in iter_linked_pages(query.path, get_page, per_page=100, max_pages=2) for row in page.rows] == [1, 2]
print("MAPPER_CHILD_IMPORT_AND_QUERY=PASS", flush=True)
