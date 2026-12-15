"""Tests for async_import_blueprint failure handling."""

from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.blueprints_updater.const import (
    BLUEPRINTS_DATA_DIR,
    ERROR_SEPARATOR,
    SourceProviderType,
)
from custom_components.blueprints_updater.exceptions import FileRevisionMismatchError
from custom_components.blueprints_updater.file_store import (
    BlueprintFileStore,
    FileRevisionPrecondition,
)
from custom_components.blueprints_updater.ha_compat import httpx
from custom_components.blueprints_updater.providers import GistProvider

PROVIDER_LOOKUP = "custom_components.blueprints_updater.coordinator.registry.get_provider"
IMPORT_URL = "https://example.com/bp.yaml"
CONFLICTING_SOURCE_URL = "https://other.example/bp.yaml"
IMPORTED_BLUEPRINT = "blueprint:\n  name: Imported\n  domain: automation\n"
EXISTING_BLUEPRINT = "blueprint:\n  name: Existing\n  domain: automation\n"
EXISTING_IMPORT_PATH = "/config/blueprints/automation/author/name.yaml"


def _provider(canonical_url: str = IMPORT_URL) -> MagicMock:
    """Build a provider mock that owns a canonical blueprint URL."""
    provider = MagicMock()
    provider.provider_type = SourceProviderType.GITHUB
    provider.normalize_url.return_value = canonical_url
    provider.get_metadata.return_value = {"author": "author", "name": "name"}
    return provider


def _patched_provider(provider):
    """Patch provider lookup for an import attempt."""
    return patch(PROVIDER_LOOKUP, return_value=provider)


def _response(url: str = IMPORT_URL) -> httpx.Response:
    """Build a successful YAML response for import tests."""
    return httpx.Response(
        HTTPStatus.OK,
        content=IMPORTED_BLUEPRINT.encode("utf-8"),
        headers={"Content-Type": "text/yaml"},
        request=httpx.Request("GET", url),
    )


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_unsupported_provider(coordinator):
    """Verify unsupported import sources fail before fetching."""
    with (
        _patched_provider(None),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint("not-a-url", confirm=True)

    assert err.value.translation_key == "unsupported_source"


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_unsafe_canonical_url(coordinator):
    """Verify provider normalization is checked with the same URL safety guard."""
    provider = _provider("http://unsafe.example/bp.yaml")

    with (
        _patched_provider(provider),
        patch.object(coordinator, "_is_safe_url", AsyncMock(side_effect=[True, False])),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "unsafe_blueprint_url"


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_empty_provider_content(coordinator):
    """Verify empty parsed provider content is rejected before metadata is used."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(coordinator, "_parse_provider_response", AsyncMock(return_value="")),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "empty_blueprint_content"
    provider.get_metadata.assert_not_called()


@pytest.mark.asyncio
async def test_async_import_blueprint_wraps_fetch_errors(coordinator):
    """Verify transport errors are exposed as service fetch errors."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator,
            "_execute_with_redirect_guard",
            AsyncMock(side_effect=httpx.HTTPError("network down")),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "fetch_blueprint_error"
    assert err.value.translation_placeholders == {"error": "network down"}


@pytest.mark.asyncio
async def test_async_import_blueprint_wraps_invalid_url_errors(coordinator):
    """Verify invalid URLs raised during fetching become service fetch errors."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator,
            "_execute_with_redirect_guard",
            AsyncMock(side_effect=httpx.InvalidURL("invalid url")),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "fetch_blueprint_error"


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_malformed_provider_metadata(coordinator):
    """Verify provider metadata must include author and name."""
    provider = _provider()
    provider.get_metadata.return_value = {"author": "author"}

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "fetch_blueprint_error"
    placeholders = err.value.translation_placeholders
    assert placeholders is not None
    assert "Malformed metadata" in placeholders["error"]


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_yaml_without_blueprint_block(coordinator):
    """Verify YAML that is syntactically valid but not a blueprint is rejected."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator, "_parse_provider_response", AsyncMock(return_value="not_blueprint: true")
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "invalid_yaml"


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_existing_non_string_source_url(coordinator):
    """Verify import conflict detection rejects malformed stored source_url values."""
    provider = _provider()
    full_path = coordinator.hass.config.path(
        BLUEPRINTS_DATA_DIR,
        "automation/author/name.yaml",
    )
    coordinator.data[full_path] = {"source_url": 123}

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "import_invalid_source_type"
    assert err.value.translation_placeholders == {"type": "int"}


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_unsafe_destination_path(coordinator):
    """Verify imported metadata cannot write outside the safe blueprint root."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        patch.object(coordinator, "_is_safe_path", return_value=False),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "unsafe_blueprint_path"


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_existing_data_with_conflicting_source(
    coordinator, tmp_path
):
    """Verify existing coordinator data with a different source_url blocks import."""
    provider = _provider()
    provider.normalize_url.side_effect = lambda url: IMPORT_URL if url == IMPORT_URL else url
    existing_path = tmp_path / "name.yaml"
    coordinator.data[str(existing_path)] = {"source_url": CONFLICTING_SOURCE_URL}

    with (
        _patched_provider(provider),
        patch.object(coordinator.hass.config, "path", return_value=str(existing_path)),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "import_path_conflict"
    placeholders = err.value.translation_placeholders
    assert placeholders is not None
    assert placeholders["existing_url"] == CONFLICTING_SOURCE_URL


@pytest.mark.asyncio
async def test_async_import_blueprint_rejects_existing_file_without_source_url(coordinator):
    """Verify an existing destination without source_url is treated as a conflict."""
    provider = _provider()
    existing_path = EXISTING_IMPORT_PATH

    with (
        _patched_provider(provider),
        patch.object(coordinator.hass.config, "path", return_value=existing_path),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        patch.object(
            BlueprintFileStore,
            "capture_precondition",
            return_value=FileRevisionPrecondition.existing("existing-hash"),
        ),
        patch(
            "builtins.open",
            mock_open(read_data=EXISTING_BLUEPRINT),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "import_path_conflict"


@pytest.mark.asyncio
async def test_import_conflict_inspection_runs_in_executor(coordinator, tmp_path):
    """Filesystem capture and disk parsing both run outside the event loop."""
    full_path = str(tmp_path / "name.yaml")
    coordinator.hass.async_add_executor_job.reset_mock()

    with (
        patch.object(coordinator, "_is_safe_path", return_value=True),
        patch.object(
            BlueprintFileStore,
            "capture_precondition",
            return_value=FileRevisionPrecondition.existing("existing-hash"),
        ) as capture_precondition,
        patch.object(
            coordinator,
            "_read_import_source_url",
            return_value=IMPORT_URL,
        ) as read_source_url,
    ):
        precondition = await coordinator._check_import_path_conflicts(
            full_path,
            "automation/author/name.yaml",
            IMPORT_URL,
        )

    assert precondition == FileRevisionPrecondition.existing("existing-hash")
    coordinator.hass.async_add_executor_job.assert_any_await(
        capture_precondition,
        full_path,
    )
    coordinator.hass.async_add_executor_job.assert_any_await(
        read_source_url,
        full_path,
    )


@pytest.mark.asyncio
async def test_async_import_blueprint_translates_revision_mismatch(coordinator):
    """A final-component symlink conflict is exposed as a service validation error."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        patch.object(
            BlueprintFileStore,
            "capture_precondition",
            side_effect=FileRevisionMismatchError("Blueprint path became a symlink"),
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "import_path_conflict"
    assert err.value.translation_placeholders == {"existing_url": "automation/author/name.yaml"}


@pytest.mark.asyncio
async def test_async_import_blueprint_allows_symlinked_ancestor(coordinator, tmp_path):
    """A non-canonical config path with only an ancestor symlink remains importable."""
    provider = _provider()
    real_directory = tmp_path / "real"
    linked_directory = tmp_path / "linked"
    real_directory.mkdir()
    linked_directory.symlink_to(real_directory, target_is_directory=True)
    destination = linked_directory / "name.yaml"

    with (
        _patched_provider(provider),
        patch.object(coordinator.hass.config, "path", return_value=str(destination)),
        patch.object(coordinator, "_is_safe_path", return_value=True),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        patch.object(
            coordinator,
            "async_install_blueprint",
            new_callable=AsyncMock,
        ) as install_blueprint,
        patch.object(
            coordinator,
            "async_request_refresh",
            new_callable=AsyncMock,
        ),
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    install_blueprint.assert_awaited_once()
    assert install_blueprint.await_args is not None
    assert install_blueprint.await_args.args[0] == str(destination)
    assert install_blueprint.await_args.kwargs["file_precondition"] == (
        FileRevisionPrecondition.missing()
    )


@pytest.mark.asyncio
async def test_async_import_blueprint_surfaces_blueprint_validation_error(coordinator):
    """Verify schema validation errors keep their translation key and detail."""
    provider = _provider()

    with (
        _patched_provider(provider),
        patch.object(
            coordinator, "_execute_with_redirect_guard", AsyncMock(return_value=_response())
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            AsyncMock(return_value=IMPORTED_BLUEPRINT),
        ),
        patch.object(
            coordinator,
            "_validate_blueprint",
            return_value=f"blueprint_validation_error{ERROR_SEPARATOR}bad schema",
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await coordinator.async_import_blueprint(IMPORT_URL, confirm=True)

    assert err.value.translation_key == "blueprint_validation_error"
    assert err.value.translation_placeholders == {"error": "bad schema"}


@pytest.mark.parametrize(
    ("url", "response_url", "expected_author", "expected_name", "expected_fetch_count"),
    [
        (
            "https://gist.github.com/example-user/gist123",
            "https://gist.githubusercontent.com/example-user/gist123/raw",
            "example-user",
            "blueprint",
            2,
        ),
        (
            "https://www.gist.github.com/example-user/gist123",
            "https://gist.githubusercontent.com/example-user/gist123/raw",
            "example-user",
            "blueprint",
            2,
        ),
        (
            "https://gist.githubusercontent.com/example-user/gist123/raw/blueprint.yaml",
            "https://gist.githubusercontent.com/example-user/gist123/raw/blueprint.yaml",
            "example-user",
            "blueprint",
            1,
        ),
    ],
)
@pytest.mark.asyncio
async def test_async_fetch_import_data_uses_guarded_gist_response_metadata(
    coordinator,
    url: str,
    response_url: str,
    expected_author: str,
    expected_name: str,
    expected_fetch_count: int,
) -> None:
    """Use guarded gist API metadata only for bare gist pages."""
    provider = GistProvider()
    response = _response(response_url)
    gist_metadata_response = httpx.Response(
        HTTPStatus.OK,
        json={
            "owner": {"login": expected_author},
            "files": {
                f"{expected_name}.yaml": {
                    "filename": f"{expected_name}.yaml",
                    "content": IMPORTED_BLUEPRINT,
                    "size": len(IMPORTED_BLUEPRINT.encode("utf-8")),
                }
            },
        },
        headers={"Content-Type": "application/json"},
        request=httpx.Request("GET", "https://api.github.com/gists/gist123"),
    )

    with (
        _patched_provider(provider),
        patch(
            "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
            return_value=MagicMock(),
        ),
        patch.object(
            coordinator,
            "_execute_with_redirect_guard",
            new_callable=AsyncMock,
            side_effect=[response, gist_metadata_response],
        ) as guarded_fetch,
        patch.object(
            coordinator,
            "_parse_provider_response",
            new_callable=AsyncMock,
            return_value=IMPORTED_BLUEPRINT,
        ),
    ):
        (
            content,
            canonical_url,
            author,
            name,
            fetched_response,
        ) = await coordinator._async_fetch_import_data(url)

    assert content == IMPORTED_BLUEPRINT
    assert author == expected_author
    assert name == expected_name
    assert fetched_response is response
    assert canonical_url == provider.normalize_url(url)
    assert guarded_fetch.await_count == expected_fetch_count
    if expected_fetch_count == 2:
        assert guarded_fetch.await_args_list[1].args[1] == "https://api.github.com/gists/gist123"


@pytest.mark.parametrize(
    ("api_files", "response_url", "expected_name"),
    [
        (
            {
                "alpha.yaml": {
                    "filename": "alpha.yaml",
                    "content": "blueprint:\n  name: Alpha\n  domain: automation\n",
                },
                "beta.yaml": {
                    "filename": "beta.yaml",
                    "content": IMPORTED_BLUEPRINT,
                },
            },
            "https://gist.githubusercontent.com/example-user/gist123/raw",
            "beta",
        ),
        (
            {
                "alpha.yaml": {
                    "filename": "alpha.yaml",
                    "content": "blueprint:\n  name: Alpha\n  domain: automation\n",
                },
                "beta.yaml": {
                    "filename": "beta.yaml",
                    "content": IMPORTED_BLUEPRINT,
                },
            },
            "https://gist.githubusercontent.com/example-user/gist123/raw/"
            "0123456789abcdef/beta.yaml",
            "beta",
        ),
        (
            {
                "alpha.yaml": {"content": IMPORTED_BLUEPRINT},
                "My Blueprint.yaml": {"truncated": True},
            },
            "https://gist.githubusercontent.com/example-user/gist123/raw/"
            "0123456789abcdef/My%20Blueprint.yaml",
            "My Blueprint",
        ),
        (
            {"Café + 100%25.yaml": {"truncated": True}},
            "https://gist.githubusercontent.com/example-user/gist123/raw/"
            "0123456789abcdef/Caf%C3%A9%20+%20100%2525%2Eyaml",
            "Café + 100%25",
        ),
        (
            {"beta.yaml": {"content": IMPORTED_BLUEPRINT}},
            "https://gist.githubusercontent.com/example-user/gist123/raw/"
            "0123456789abcdef/missing.yaml",
            "beta",
        ),
    ],
)
@pytest.mark.asyncio
async def test_async_fetch_import_data_matches_gist_filename_to_content(
    coordinator,
    api_files: dict[str, object],
    response_url: str,
    expected_name: str,
) -> None:
    """Select the Gist filename that matches the fetched file, not the first YAML entry."""
    provider = GistProvider()
    response = _response(response_url)
    gist_metadata_response = httpx.Response(
        HTTPStatus.OK,
        json={"owner": {"login": "example-user"}, "files": api_files},
        headers={"Content-Type": "application/json"},
        request=httpx.Request("GET", "https://api.github.com/gists/gist123"),
    )

    with (
        _patched_provider(provider),
        patch(
            "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
            return_value=MagicMock(),
        ),
        patch.object(
            coordinator,
            "_execute_with_redirect_guard",
            new_callable=AsyncMock,
            side_effect=[response, gist_metadata_response],
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            new_callable=AsyncMock,
            return_value=IMPORTED_BLUEPRINT,
        ),
    ):
        _, _, _, name, _ = await coordinator._async_fetch_import_data(
            "https://gist.github.com/example-user/gist123"
        )

    assert name == expected_name


@pytest.mark.asyncio
async def test_async_fetch_import_data_ignores_metadata_from_different_gist_revision(
    coordinator,
) -> None:
    """Do not apply a renamed filename when the Gist changed after content was fetched."""
    provider = GistProvider()
    response = _response("https://gist.githubusercontent.com/example-user/gist123/raw")
    gist_metadata_response = httpx.Response(
        HTTPStatus.OK,
        json={
            "owner": {"login": "example-user"},
            "files": {
                "renamed.yaml": {
                    "filename": "renamed.yaml",
                    "content": "blueprint:\n  name: Renamed\n  domain: automation\n",
                }
            },
        },
        headers={"Content-Type": "application/json"},
        request=httpx.Request("GET", "https://api.github.com/gists/gist123"),
    )

    with (
        _patched_provider(provider),
        patch(
            "custom_components.blueprints_updater.coordinator.get_guarded_async_client",
            return_value=MagicMock(),
        ),
        patch.object(
            coordinator,
            "_execute_with_redirect_guard",
            new_callable=AsyncMock,
            side_effect=[response, gist_metadata_response],
        ),
        patch.object(
            coordinator,
            "_parse_provider_response",
            new_callable=AsyncMock,
            return_value=IMPORTED_BLUEPRINT,
        ),
    ):
        _, _, _, name, _ = await coordinator._async_fetch_import_data(
            "https://gist.github.com/example-user/gist123"
        )

    assert name == "gist123"
