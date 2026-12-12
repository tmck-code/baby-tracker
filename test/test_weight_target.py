import pytest

from test.helper import post, utc
from test.test_migration import build_old_database, open_app

URL   = '/api/settings/weight-target'
BANDS = [
    {'start_week': 0, 'end_week': 2, 'grams_per_week': 200},
    {'start_week': 2, 'end_week': 12, 'grams_per_week': 150},
]
LIMITS = {'max_rows': 10, 'max_week': 104, 'max_grams_per_week': 1000}


class TestWeightTarget:
    def test_empty_by_default(self, client):
        result = client.get(URL).json()

        assert result == {'targets': [], 'anchor': None, 'limits': LIMITS}

    def test_round_trip(self, client):
        saved  = client.put(URL, json={'targets': BANDS}).json()
        loaded = client.get(URL).json()

        assert saved['targets'] == BANDS
        assert loaded == saved

    def test_save_replaces_previous(self, client):
        client.put(URL, json={'targets': BANDS})
        client.put(URL, json={'targets': BANDS[:1]})

        assert client.get(URL).json()['targets'] == BANDS[:1]

    def test_delete_clears(self, client):
        client.put(URL, json={'targets': BANDS})
        result = client.delete(URL).json()

        assert result['targets'] == []
        assert client.get(URL).json()['targets'] == []

    def test_anchor_is_earliest_weigh_in(self, client):
        post(client, 'weights', {'logged_at': utc('09:00'), 'grams': 3700})
        post(client, 'weights', {'logged_at': utc('07:00'), 'grams': 3600})
        post(client, 'weights', {'logged_at': utc('11:00'), 'grams': 3800})

        result = client.get(URL).json()['anchor']

        assert result == {'at': utc('07:00'), 'grams': 3600}


@pytest.mark.parametrize('targets', [
    [],
    [{'start_week': 1, 'end_week': 2, 'grams_per_week': 100}],                                  # first not week 0
    [BANDS[0], {'start_week': 3, 'end_week': 5, 'grams_per_week': 100}],                        # gap
    [BANDS[0], {'start_week': 1, 'end_week': 5, 'grams_per_week': 100}],                        # overlap
    [{'start_week': 0, 'end_week': 0, 'grams_per_week': 100}],                                  # empty band
    [{'start_week': 0, 'end_week': 105, 'grams_per_week': 100}],                                # past max week
    [{'start_week': 0, 'end_week': 2, 'grams_per_week': 0}],
    [{'start_week': 0, 'end_week': 2, 'grams_per_week': 1001}],
    [{'start_week': 0, 'end_week': 2.5, 'grams_per_week': 100}],                                # not an int
    [{'start_week': i, 'end_week': i + 1, 'grams_per_week': 100} for i in range(11)],           # too many
])
def test_invalid_rejected_and_nothing_saved(client, targets):
    status = client.put(URL, json={'targets': targets}).status_code

    assert status == 422
    assert client.get(URL).json()['targets'] == []


def test_babies_are_isolated(make_client):
    one = make_client('one@example.com', 'One')
    two = make_client('two@example.com', 'Two')
    one.put(URL, json={'targets': BANDS})
    post(one, 'weights', {'logged_at': utc('07:00'), 'grams': 3600})

    result = two.get(URL).json()

    assert result['targets'] == []
    assert result['anchor'] is None
    two.delete(URL)
    assert one.get(URL).json()['targets'] == BANDS


def test_old_database_opens_and_endpoint_works(db_path, clock):
    build_database = build_old_database
    build_database(db_path)
    with open_app(db_path) as upgraded:
        before = upgraded.get(URL).json()
        saved  = upgraded.put(URL, json={'targets': BANDS}).json()

    assert before['targets'] == []
    assert saved['targets'] == BANDS
