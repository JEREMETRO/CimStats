from pathlib import Path
import numpy as np
import pytest
import map_analysis


def test_split_alignment_scores_match_independent_terminals():
    # Includes zeros, ambiguous ties and unequal sampled leg lengths.
    rng = np.random.default_rng(20261018)
    for count in (2, 7, 19):
        similarity = rng.integers(0, 7, (count, count)).astype(float)/3
        cuts = list(range(1, count))
        expected = {cut: map_analysis._align(similarity[:cut, cut:][:, ::-1])[0] for cut in cuts}
        assert map_analysis._split_alignment_scores(similarity, cuts) == expected


def test_split_alignment_checks_cancellation_while_advancing():
    class Cancelled(Exception):
        pass
    calls = []
    def cancel():
        calls.append(True)
        if len(calls) == 3:
            raise Cancelled()
    with pytest.raises(Cancelled):
        map_analysis._split_alignment_scores(np.ones((20, 20)), [5, 10, 15], cancel)
    assert len(calls) == 3


def test_proximity_matches_original_including_height_and_distance_boundaries():
    rng = np.random.default_rng(22)
    a = rng.normal(size=(40, 3))*300
    b = np.concatenate((a, a+[250., 0., 0.], a+[0., 6., 0.], a+[0., 6.001, 0.]))
    delta = a[:, None, :]-b[None, :, :]
    distance = np.linalg.norm(delta, axis=2)
    expected = np.where((distance <= 250)&(np.abs(delta[:, :, 1]) <= 6), np.exp(-(distance/120)**2), 0.)
    np.testing.assert_array_equal(map_analysis._proximity(a, b), expected)


def test_native_distribution_reuses_open_source_metadata(monkeypatch):
    import dnfile
    import map_geometry
    source = Path(map_geometry.__file__).resolve().parents[1]/'game_runtime/Managed/Assembly-CSharp.dll'
    expected = map_geometry.native_distribution_tables(source)
    metadata = dnfile.dnPE(str(source))
    try:
        def unexpected_parse(*args, **kwargs):
            raise AssertionError('Source metadata was already parsed for this extraction')
        monkeypatch.setattr(dnfile, 'dnPE', unexpected_parse)
        assert map_geometry.native_distribution_tables(source, source_metadata=metadata) == expected
        # The caller still owns the mapping for probe/other native readers.
        assert metadata.get_data(metadata.net.mdtables.MethodDef[0].Rva, 1)
    finally:
        metadata.close()


def test_route_geometry_memo_reuses_curves_and_lanes_without_changing_input(monkeypatch):
    from copy import deepcopy
    import map_geometry as g
    road = dict(id=1, start=2, end=3,
        curves=[[(0., 0., 0.), (30., 0., 0.), (70., 0., 0.), (100., 0., 0.)]],
        lanes=[dict(index=0, offset=2., type_mask=0x1000100)])
    before = deepcopy(road)
    refs = [dict(id=1, mask=1, reverse=False)]
    expected = g.route_leg(refs, {1: road})
    expected_lane = g.route_leg(refs, {1: road}, lane_selection=((0,), ()))
    calls = []
    sample = g.sample_curve
    def sampled(controls):
        calls.append(True)
        return sample(controls)
    monkeypatch.setattr(g, 'sample_curve', sampled)
    cache = {}
    for _ in range(5):
        assert g.route_leg(refs, {1: road}, geometry_cache=cache) == expected
        assert g.route_leg(refs, {1: road}, lane_selection=((0,), ()), geometry_cache=cache) == expected_lane
    assert len(calls) <= 2
    assert road == before
    # A new extraction does not reuse old input's geometry at the same ID.
    road['curves'][0][-1] = (110., 0., 0.)
    assert g.route_leg(refs, {1: road}, geometry_cache={}) != expected


def test_foreign_depot_and_its_reversing_access_road_split_operating_directions():
    from dataclasses import replace

    from map_geometry import restore_depot_turnarounds
    from map_model import MapBuilding, MapRoad, MapRoute, MapSnapshot, MapStop, RouteDirection
    from map_visibility import operating_leg_indices

    house = MapBuilding(10, 'bus-depot-01', '发车车厂', (0., 0., 0.))
    depot = MapBuilding(11, 'bus-depot-01', '折返车厂', (100., 0., 0.),
                        ((90., 0., -10.), (110., 0., -10.), (110., 0., 10.), (90., 0., 10.)))
    garage_stop = MapStop(11, '折返车厂', depot.position)
    connector = MapStop(12, '', (100., 0., 1.), False)
    road = MapRoad(15, 'depot-road', '', ())
    origin = MapRoute(1, '1路', 1, 'a', '公司', 'bus', (20, 11, 21), (),
                      RouteDirection('circular'), depot_id=10)
    through = replace(origin, id=2, stop_ids=(20, 12, 21),
                      leg_road_spans=(((15, 0, False, 0., 4.),), ((15, 0, True, 0., 4.),)))
    unconfirmed = replace(through, id=3, leg_road_spans=())
    snapshot = MapSnapshot(roads=(road,), buildings=(house, depot), stops=(garage_stop, connector),
                           routes=(origin, through, unconfirmed))

    result = restore_depot_turnarounds(snapshot)
    assert [(r.direction.kind, r.direction.terminal_index) for r in result.routes] == [
        ('roundtrip', 1), ('roundtrip', 1), ('circular', None)]
    assert tuple(operating_leg_indices(result.routes[0], 'down', leg_count=2)) == (0,)
    assert tuple(operating_leg_indices(result.routes[0], 'up', leg_count=2)) == (1,)
    assert result.stops[0].can_stop is False
    assert snapshot.routes[0].direction.kind == 'circular'
