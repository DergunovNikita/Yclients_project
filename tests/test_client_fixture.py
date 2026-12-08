"""The shared `client` fixture and the cleanup that keeps one test's dependency overrides from reaching the next."""
import api
import pytest


def test_a_test_that_dies_before_its_own_cleanup_leaves_an_override_on_the_app():
    with pytest.raises(RuntimeError):
        api.app.dependency_overrides[api.get_async_db] = lambda: None
        raise RuntimeError('the test failed before it could clear the override')


def test_the_next_test_starts_without_the_override_the_previous_one_left():
    """Pairs with the test above and relies on running right after it, in file order."""
    assert api.app.dependency_overrides == {}


@pytest.mark.asyncio
async def test_the_client_reaches_the_app_through_the_tests_own_session(client, async_session):
    override = api.app.dependency_overrides[api.get_async_db]

    assert await anext(override()) is async_session
    assert (await client.get('/dashboard/reports')).status_code == 200
