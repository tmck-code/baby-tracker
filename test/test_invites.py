'Invites, members, leaving and switching between babies.'

import pytest

from babytracker import db
from babytracker.auth import INVITE_HOURS

from test.helper import utc


@pytest.fixture(autouse=True)
def public_url(monkeypatch):
    monkeypatch.setenv('BABY_PUBLIC_URL', 'https://baby.example.com')


def invite(client):
    response = client.post('/api/invites')
    assert response.status_code == 201, response.text
    body = response.json()
    return body, body['url'].rsplit('/', 1)[1]


def accept(client, token):
    return client.post(f'/api/invites/{token}/accept')


def member_id(client, email):
    return next(m['user_id'] for m in client.get('/api/members').json() if m['email'] == email)


def current_baby(client):
    return (client.get('/api/me').json()['baby'] or {}).get('name')


class TestCreate:
    def test_returns_url_and_qr(self, client):
        body, token = invite(client)
        assert '/join/' in body['url'] and token
        assert '<svg' in body['qr_svg']
        assert body['expires_at']

    def test_listed_until_revoked(self, client):
        body, _ = invite(client)
        assert [i['id'] for i in client.get('/api/invites').json()] == [body['id']]
        assert client.delete(f'/api/invites/{body["id"]}').status_code == 204
        assert client.get('/api/invites').json() == []


class TestAccept:
    def test_preview_names_the_baby(self, client, make_client):
        _, token = invite(client)
        guest = make_client('g@example.com')
        response = guest.get(f'/api/invites/{token}/preview')
        assert response.status_code == 200
        assert response.json()['baby_name'] == 'A'
        assert response.json()['member'] is False

    def test_accept_joins_and_switches_baby(self, client, make_client):
        _, token = invite(client)
        guest = make_client('g@example.com', 'Own')
        assert current_baby(guest) == 'Own'
        response = accept(guest, token)
        assert response.status_code == 200
        assert response.json()['name'] == 'A'
        assert current_baby(guest) == 'A'
        assert {b['name'] for b in guest.get('/api/me').json()['babies']} == {'Own', 'A'}
        assert guest.get('/api/status').status_code == 200

    def test_joined_user_sees_the_babys_data(self, client, make_client):
        client.post('/api/nappies', json={'logged_at': utc('10:00'), 'wet': True})
        _, token = invite(client)
        guest = make_client('g@example.com')
        accept(guest, token)
        events = guest.get('/api/events', params={'start': utc('00:00'), 'end': utc('23:59')}).json()
        assert len(events['nappies']) == 1

    def test_single_use(self, client, make_client):
        _, token = invite(client)
        assert accept(make_client('g1@example.com'), token).status_code == 200
        second = accept(make_client('g2@example.com'), token)
        assert (second.status_code, second.json()['detail']) == (410, 'invite_used')

    def test_expires_after_invite_hours(self, client, make_client, clock):
        _, token = invite(client)
        clock.advance(minutes=INVITE_HOURS * 60, seconds=1)
        guest    = make_client('g@example.com')
        response = accept(guest, token)
        assert (response.status_code, response.json()['detail']) == (410, 'invite_expired')
        assert guest.get(f'/api/invites/{token}/preview').status_code == 410

    def test_still_valid_just_before_expiry(self, client, make_client, clock):
        _, token = invite(client)
        clock.advance(minutes=INVITE_HOURS * 60 - 1, seconds=59)
        assert accept(make_client('g@example.com'), token).status_code == 200

    def test_revoked(self, client, make_client):
        body, token = invite(client)
        client.delete(f'/api/invites/{body["id"]}')
        response = accept(make_client('g@example.com'), token)
        assert (response.status_code, response.json()['detail']) == (410, 'invite_revoked')

    def test_unknown_token(self, make_client):
        assert accept(make_client('g@example.com'), 'nope').status_code == 404


class TestInvitesOfOtherBabies:
    def test_cannot_revoke_or_list_another_babys_invites(self, make_client):
        a, b = make_client('a@example.com', 'A'), make_client('b@example.com', 'B')
        body, token = invite(a)
        assert b.delete(f'/api/invites/{body["id"]}').status_code == 404
        assert b.get('/api/invites').json() == []
        assert accept(make_client('g@example.com'), token).status_code == 200

    def test_invite_made_by_a_non_member_is_for_their_own_baby(self, make_client):
        a, b = make_client('a@example.com', 'A'), make_client('b@example.com', 'B')
        _, token = invite(b)
        guest = make_client('g@example.com')
        assert guest.get(f'/api/invites/{token}/preview').json()['baby_name'] == 'B'
        assert a.get('/api/invites').json() == []

    def test_no_baby_session_cannot_create_invites(self, make_client):
        loner = make_client('l@example.com')
        for method, path in (('POST', '/api/invites'), ('GET', '/api/invites'), ('DELETE', '/api/invites/1')):
            response = loner.request(method, path)
            assert (response.status_code, response.json()['detail']) == (409, 'no_baby')


class TestMembers:
    @pytest.fixture
    def shared(self, client, make_client):
        _, token = invite(client)
        guest = make_client('g@example.com')
        accept(guest, token)
        return client, guest

    def test_list(self, shared):
        owner, guest = shared
        members = owner.get('/api/members').json()
        assert sorted(m['email'] for m in members) == ['a@example.com', 'g@example.com']
        assert [m['email'] for m in members if m['me']] == ['a@example.com']

    def test_remove_member(self, shared):
        owner, guest = shared
        assert owner.delete(f'/api/members/{member_id(owner, "g@example.com")}').status_code == 204
        assert [m['email'] for m in owner.get('/api/members').json()] == ['a@example.com']

    def test_removed_member_session_has_no_baby(self, shared):
        owner, guest = shared
        owner.delete(f'/api/members/{member_id(owner, "g@example.com")}')
        for path in ('/api/status', '/api/reminders', '/api/members'):
            response = guest.get(path)
            assert (response.status_code, response.json()['detail']) == (409, 'no_baby'), path

    def test_remove_non_member_is_404(self, shared):
        assert shared[0].delete('/api/members/99999').status_code == 404

    def test_leave(self, shared):
        owner, guest = shared
        assert guest.post('/api/members/leave').status_code == 204
        assert [m['email'] for m in owner.get('/api/members').json()] == ['a@example.com']
        assert guest.get('/api/status').status_code == 409

    def test_leave_switches_to_next_baby(self, shared, make_client):
        owner, _ = shared
        _, token = invite(owner)
        other = make_client('o@example.com', 'Own')
        accept(other, token)
        assert current_baby(other) == 'A'
        other.post('/api/members/leave')
        assert current_baby(other) == 'Own'


class TestLastMember:
    def test_cannot_leave(self, client):
        response = client.post('/api/members/leave')
        assert (response.status_code, response.json()['detail']) == (409, 'last_member')

    def test_cannot_remove_yourself(self, client):
        response = client.delete(f'/api/members/{member_id(client, "a@example.com")}')
        assert (response.status_code, response.json()['detail']) == (409, 'last_member')

    def test_second_to_last_can_go_then_last_is_stuck(self, client, make_client):
        _, token = invite(client)
        guest = make_client('g@example.com')
        accept(guest, token)
        assert client.post('/api/members/leave').status_code == 204
        assert guest.post('/api/members/leave').status_code == 409


class TestBabies:
    def test_create_baby_switches_to_it(self, client):
        response = client.post('/api/babies', json={'name': ' Twin '})
        assert response.status_code == 201
        assert response.json()['name'] == 'Twin'
        assert current_baby(client) == 'Twin'

    def test_create_baby_needs_a_name(self, client):
        assert client.post('/api/babies', json={'name': ''}).status_code == 422

    def test_switch(self, client):
        mine  = client.get('/api/me').json()['baby']['id']
        other = client.post('/api/babies', json={'name': 'Twin'}).json()['id']
        assert client.put('/api/session/baby', json={'baby_id': mine}).status_code == 200
        assert current_baby(client) == 'A'
        client.put('/api/session/baby', json={'baby_id': other})
        assert current_baby(client) == 'Twin'

    def test_switch_data_follows(self, client):
        client.post('/api/nappies', json={'logged_at': utc('10:00'), 'wet': True})
        mine = client.get('/api/me').json()['baby']['id']
        client.post('/api/babies', json={'name': 'Twin'})
        window = {'start': utc('00:00'), 'end': utc('23:59')}
        assert client.get('/api/events', params=window).json()['nappies'] == []
        client.put('/api/session/baby', json={'baby_id': mine})
        assert len(client.get('/api/events', params=window).json()['nappies']) == 1

    def test_switch_to_someone_elses_baby_is_404(self, client, make_client):
        other = make_client('b@example.com', 'B')
        theirs = other.get('/api/me').json()['baby']['id']
        assert client.put('/api/session/baby', json={'baby_id': theirs}).status_code == 404
        assert current_baby(client) == 'A'


def test_clock_is_the_db_clock(clock):
    assert db.utcnow() == clock()
