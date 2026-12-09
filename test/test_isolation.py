'Two users, two babies: nothing one baby logs is visible to, or changeable by, the other.'

import pytest

from test.helper import NOW, utc

WINDOW  = {'start': utc('00:00'), 'end': utc('23:59')}
DAILY   = {'tz': 'UTC', 'end': '2026-03-10'}
REMIND  = {'title': 'Drops', 'every': 1, 'unit': 'days', 'tz': 'UTC'}
DONE    = {'started_at': utc('10:00'), 'ended_at': utc('10:30')}
RUNNING = {'started_at': utc('11:00')}

# collection -> body that creates a finished row, and the body that creates a running one (if timed)
FINISHED = {
    'sleeps':    DONE,
    'feeds':     {**DONE, 'kind': 'breast'},
    'nappies':   {'logged_at': utc('10:00'), 'wet': True},
    'weights':   {'logged_at': utc('10:00'), 'grams': 4000},
    'expresses': {**DONE, 'amount_ml': 80},
}
TIMED = {
    'sleeps':    RUNNING,
    'feeds':     {**RUNNING, 'kind': 'breast'},
    'expresses': RUNNING,
}
READS = ('events', 'status', 'summary', 'daily', 'breast-rate', 'reminders')


def create(client, collection, body):
    response = client.post(f'/api/{collection}', json=body)
    assert response.status_code == 201, response.text
    return response.json()['id']


@pytest.fixture
def pair(make_client):
    return make_client('a@example.com', 'A'), make_client('b@example.com', 'B')


def read(client, name):
    params = {'events': WINDOW, 'summary': WINDOW, 'daily': DAILY, 'breast-rate': {'at': NOW}}.get(name, {})
    response = client.get(f'/api/{name}', params=params)
    assert response.status_code == 200, response.text
    return response.json()


class TestListsAreScoped:
    def test_other_babys_rows_are_invisible_everywhere(self, pair):
        a, b = pair
        for collection, body in FINISHED.items():
            create(b, collection, body)
        create(b, 'reminders', REMIND)
        before = {name: read(a, name) for name in READS}

        assert before['events'] == {'sleeps': [], 'feeds': [], 'nappies': [], 'weights': [], 'expresses': []}
        assert before['reminders'] == []
        summary = before['summary']
        assert (summary['sleep_count'], summary['feed_count'], summary['nappy_count'], summary['express_count']) == (0, 0, 0, 0)
        assert summary['weight_g'] is None
        assert all(day['sleep_count'] == 0 and day['feed_count'] == 0 for day in before['daily'])
        assert all(read(b, 'events')[key] for key in ('sleeps', 'feeds', 'nappies', 'weights', 'expresses'))

    @pytest.mark.parametrize('collection', sorted(TIMED))
    def test_running_row_is_not_in_other_babys_status(self, pair, collection):
        a, b = pair
        create(b, collection, TIMED[collection])
        assert read(a, 'status') == read(pair[0], 'status')
        assert not any(read(a, 'status').get(key) for key in ('sleep', 'feed', 'express'))


class TestCrossAccessIs404:
    @pytest.mark.parametrize(('collection', 'method', 'suffix', 'body'), [
        ('sleeps',    'PUT',    '',         {}),
        ('sleeps',    'DELETE', '',         None),
        ('sleeps',    'POST',   '/stop',    {}),
        ('sleeps',    'POST',   '/pause',   {}),
        ('sleeps',    'POST',   '/resume',  {}),
        ('feeds',     'PUT',    '',         {'kind': 'breast'}),
        ('feeds',     'DELETE', '',         None),
        ('feeds',     'POST',   '/stop',    {}),
        ('feeds',     'POST',   '/pause',   {}),
        ('feeds',     'POST',   '/resume',  {}),
        ('feeds',     'POST',   '/side',    {'side': 'left'}),
        ('nappies',   'PUT',    '',         {'wet': True}),
        ('nappies',   'DELETE', '',         None),
        ('weights',   'PUT',    '',         {'grams': 5000}),
        ('weights',   'DELETE', '',         None),
        ('expresses', 'PUT',    '',         {'amount_ml': 50}),
        ('expresses', 'DELETE', '',         None),
        ('expresses', 'POST',   '/stop',    {}),
        ('expresses', 'POST',   '/pause',   {}),
        ('expresses', 'POST',   '/resume',  {}),
    ])
    def test_row_of_another_baby(self, pair, collection, method, suffix, body):
        a, b = pair
        row_id = create(b, collection, TIMED.get(collection, FINISHED[collection]))
        # a has its own row too, so ids overlap and only the baby decides
        create(a, collection, FINISHED[collection])
        response = a.request(method, f'/api/{collection}/{row_id}{suffix}', json=body)
        assert response.status_code == 404, response.text

    def test_delete_does_not_remove_it_for_the_owner(self, pair):
        a, b = pair
        row_id = create(b, 'nappies', FINISHED['nappies'])
        a.delete(f'/api/nappies/{row_id}')
        assert len(read(b, 'events')['nappies']) == 1

    @pytest.mark.parametrize(('method', 'suffix', 'body'), [
        ('PUT',    '',             REMIND),
        ('DELETE', '',             None),
        ('POST',   '/pause',       {}),
        ('POST',   '/resume',      {}),
        ('POST',   '/complete',    {}),
        ('GET',    '/completions', None),
    ])
    def test_reminder_of_another_baby(self, pair, method, suffix, body):
        a, b = pair
        row_id = create(b, 'reminders', REMIND)
        response = a.request(method, f'/api/reminders/{row_id}{suffix}', json=body)
        assert response.status_code == 404, response.text
        assert len(read(b, 'reminders')) == 1

    def test_completion_of_another_baby(self, pair, clock):
        a, b = pair
        row_id = create(b, 'reminders', REMIND)
        clock.advance(minutes=5)
        done = b.post(f'/api/reminders/{row_id}/complete', json={})
        assert done.status_code == 201, done.text
        tick = done.json()['completion']['id']
        response = a.delete(f'/api/reminders/{row_id}/completions/{tick}')
        assert response.status_code == 404
        assert len(b.get(f'/api/reminders/{row_id}/completions').json()) == 1


class TestSingleInProgressIsPerBaby:
    @pytest.mark.parametrize('collection', sorted(TIMED))
    def test_running_row_does_not_block_other_baby(self, pair, collection):
        a, b = pair
        create(a, collection, TIMED[collection])
        assert a.post(f'/api/{collection}', json=TIMED[collection]).status_code == 409
        create(b, collection, TIMED[collection])


class TestBreastEstimateSettings:
    def test_one_babys_settings_do_not_change_the_others(self, pair):
        a, b = pair
        before = (b.get('/api/settings/breast-estimate').json(), read(b, 'breast-rate'))
        saved  = a.put('/api/settings/breast-estimate', json={'default_ml': 77, 'manual_rate_ml_per_min': 3.5, 'scope': 'all'})
        assert saved.status_code == 200, saved.text
        assert a.get('/api/settings/breast-estimate').json() != before[0]
        assert (b.get('/api/settings/breast-estimate').json(), read(b, 'breast-rate')) == before

    def test_reset_only_affects_own_baby(self, pair):
        a, b = pair
        for client in (a, b):
            client.put('/api/settings/breast-estimate', json={'default_ml': 60, 'scope': 'all'})
        mine = b.get('/api/settings/breast-estimate').json()
        a.delete('/api/settings/breast-estimate')
        assert b.get('/api/settings/breast-estimate').json() == mine
