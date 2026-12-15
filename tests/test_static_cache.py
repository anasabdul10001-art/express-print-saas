"""Pages and scripts are revalidated on each visit, so a release never mixes old and new files."""


def test_frontend_files_are_revalidated(client):
    for path in ("/translations.js", "/app/settings.html", "/"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path
