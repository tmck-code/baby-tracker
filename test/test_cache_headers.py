from test.helper import post, utc

DAY = {'start': utc('00:00'), 'end': utc('00:00', day=11)}


class TestCacheHeaders:
    def test_events_are_never_stored(self, client):
        response = client.get('/api/events', params=DAY)

        assert response.headers['cache-control'] == 'no-store'

    def test_new_entry_is_in_the_next_read_of_the_same_url(self, client):
        before = client.get('/api/events', params=DAY)
        post(client, 'nappies', {'logged_at': utc('09:15'), 'wet': True})
        after = client.get('/api/events', params=DAY)

        assert before.headers['cache-control'] == 'no-store'
        assert [n['logged_at'] for n in after.json()['nappies']] == [utc('09:15')]

    def test_frontend_is_revalidated(self, anon_client):
        response = anon_client.get('/')

        assert response.headers['cache-control'] == 'no-cache'
