import asyncio
import inspect
import json
import httpx
import pytest
from parseapi import ParseAPI, AsyncParseAPI, ParseAPIError

@pytest.mark.parametrize('asynchronous', [False, True])
def test_explicit_verification_and_basic_email_use_21(asynchronous):
    calls = []
    result = {'email': 'a+b@example.com', 'valid': True, 'deliverable': False, 'catchall': None, 'future': 0}
    def handler(request):
        calls.append(request)
        assert request.headers['X-API-Version'] == '2.4.0'
        return httpx.Response(200, json=result)
    async def run_async():
        async with AsyncParseAPI('fixture', transport=httpx.MockTransport(handler)) as client:
            assert inspect.iscoroutinefunction(client.email) is True
            await AsyncParseAPI.email(client, result['email'])
            await client.email(result['email'])
            assert await client.email_verify(result['email']) == result
            verify = client.email.verify
            assert await verify(result['email']) == result
            assert await client.email(result['email'], deep=True) == result
    if asynchronous:
        asyncio.run(run_async())
    else:
        with ParseAPI('fixture', transport=httpx.MockTransport(handler)) as client:
            assert inspect.iscoroutinefunction(client.email) is False
            ParseAPI.email(client, result['email'])
            client.email(result['email'])
            assert client.email_verify(result['email']) == result
            verify = client.email.verify
            assert verify(result['email']) == result
            assert client.email(result['email'], deep=True) == result
    assert len(calls) == 5
    assert all(r.method == 'GET' and r.url.path == '/email/a+b@example.com' for r in calls[:2])
    for request in calls[2:]:
        assert request.method == 'GET' and request.url.path == '/email/verify'
        assert dict(request.url.params) == {'email': result['email']} and request.content == b''
    assert 'deep' not in result

@pytest.mark.parametrize('asynchronous', [False, True])
def test_verification_does_not_retry_uncertain_failure(asynchronous):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(503, json={'code': 'unavailable', 'message': 'Unavailable'}, headers={'Retry-After': '0'})
    async def run_async():
        async with AsyncParseAPI('fixture', transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ParseAPIError):
                await client.email_verify('person@example.com')
    if asynchronous:
        asyncio.run(run_async())
    else:
        with ParseAPI('fixture', transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ParseAPIError):
                client.email_verify('person@example.com')
    assert len(calls) == 1
