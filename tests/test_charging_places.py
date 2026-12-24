"""Private places must never guess a location or rewrite another session's tariff."""
import time
from types import SimpleNamespace

import pytest
import db as D
import db_reader as W
import charging_places as P
from schema import ensure_schema


@pytest.fixture
def store(tmp_path, monkeypatch):
    db = D.Database(str(tmp_path/'places.db'))
    db.ensure_vehicle('CAR1', 'B10', 2025)
    db.ensure_vehicle('CAR2', 'B10', 2025)
    monkeypatch.setattr(W, 'DB_PATH', str(tmp_path/'places.db'))
    monkeypatch.setattr(W, '_current_vehicle_id', lambda: 1)
    return db


def place(store, vehicle=1, name='Home', lat=45, rate=.3):
    cur=store._conn.execute('INSERT INTO charging_places (vehicle_id,name,latitude,longitude,radius_m,rate) VALUES (?,?,?,9,100,?)', (vehicle,name,lat,rate))
    store._conn.commit()
    return cur.lastrowid


def frame(**overrides):
    d=dict(latitude=45,longitude=9,timestamp_ms=int(time.time()*1000),gear='P',speed_kmh=0,
           dc_gun_connected=False,soc=50,odometer_km=1000)
    d.update(overrides)
    return SimpleNamespace(**d)


def closed(store, pid=None, **values):
    cid=store.create_charge(1,frame())
    store._conn.execute("UPDATE charges SET ended_at='2026-09-26T12:00:00+00:00',energy_added_kwh=10 WHERE id=?",(cid,))
    for k,v in values.items():
        store._conn.execute(f'UPDATE charges SET {k}=? WHERE id=?',(v,cid))
    store._conn.commit()
    return cid


def row(store,cid):
    return dict(store._conn.execute('SELECT * FROM charges WHERE id=?',(cid,)).fetchone())


def test_auto_snapshot_is_per_vehicle_and_editing_place_does_not_change_it(store):
    pid=place(store);place(store,vehicle=2,rate=.9)
    cid=store.create_charge(1,frame())
    assert row(store,cid)['charging_place_rate']==.3
    store._conn.execute('UPDATE charging_places SET rate=.8,name="Changed" WHERE id=?',(pid,));store._conn.commit()
    assert row(store,cid)['charging_place_name']=='Home'
    assert row(store,cid)['charging_place_rate']==.3
    assert row(store,cid)['location_type']=='HOME'


@pytest.mark.parametrize('change',[{'latitude':None},{'longitude':None},{'latitude':0,'longitude':0},
 {'latitude':float('nan')},{'longitude':181},{'timestamp_ms':0},
 {'timestamp_ms':int((time.time()+600)*1000)},
 {'gear':'D'},{'speed_kmh':1},{'dc_gun_connected':True},{'latitude':46}])
def test_unreliable_or_outside_position_never_matches(store,change):
    place(store)
    assert P.match(store._conn,1,frame(**change)) is None


def test_stale_parked_gps_and_unknown_dc_gun_match(store):
    pid=place(store)
    assert P.match(store._conn,1,frame(timestamp_ms=int((time.time()-3600)*1000)))['id']==pid
    assert P.match(store._conn,1,frame(dc_gun_connected=None))['id']==pid


def test_overlapping_and_disabled_zones(store):
    a=place(store);b=place(store,name='Nearby',lat=45.0001)
    assert P.match(store._conn,1,frame()) is None
    store._conn.execute('UPDATE charging_places SET enabled=0 WHERE id=?',(b,))
    assert P.match(store._conn,1,frame())['id']==a


def test_reconstructed_charge_matches_place_and_prices(store):
    pid=place(store)
    cid=store.create_reconstructed_charge(1,40,'2026-09-25T10:00:00+00:00',frame(soc=60))
    r=row(store,cid)
    assert r['charging_place_id']==pid
    assert r['location_type']=='HOME'
    assert r['cost']==round(r['energy_added_kwh']*.3,2)


def test_manual_assignment_preserves_cost_and_gps(store):
    pid=place(store,lat=46)
    cid=closed(store,cost=12.34,cost_manual=1)
    W.assign_charging_place(cid,pid)
    r=row(store,cid)
    assert (r['cost'],r['cost_manual'],r['latitude'])==(12.34,1,45)
    assert r['charging_place_source']=='manual'
    W.set_charge_cost(cid,None)
    assert row(store,cid)['cost']==3


def test_frozen_rate_survives_retag_and_global_price_changes(store):
    place(store);cid=closed(store)
    W.set_setting('price_home_kwh','9')
    W.update_charge_type(cid,'HOME')
    assert row(store,cid)['cost']==3
    W.update_charge_type(cid,'AC')
    assert row(store,cid)['cost']==3


def test_zero_rate_free_flag_and_measured_energy(store):
    pid=place(store,rate=0);cid=closed(store)
    W.update_charge_type(cid,'HOME');assert row(store,cid)['cost']==0
    store._conn.execute('UPDATE charges SET charging_place_rate=.3,ac_energy_kwh=12 WHERE id=?',(cid,));store._conn.commit()
    W.update_charge_type(cid,'HOME');assert row(store,cid)['cost']==3.6
    W.update_charge_type(cid,'HOME',_free=1);assert row(store,cid)['cost']==0


def test_manual_assignment_rejects_other_car_and_allows_open_charge(store):
    from starlette.testclient import TestClient
    import main
    W.set_setting('setup_complete', '1')
    other_pid = place(store, vehicle=2)
    cid = closed(store)
    with pytest.raises(ValueError):
        W.assign_charging_place(cid, other_pid)

    pid = place(store, name='Casa', lat=46, rate=.25)
    # Active charge starts away from any saved place (so it begins unassigned)
    active = store.create_charge(1, frame(latitude=45, longitude=9, soc=50))
    assert row(store, active)['charging_place_id'] is None
    # Simulate SoC rising to 60% while charging
    store._conn.execute(
        "INSERT INTO positions (vehicle_id, recorded_at, soc, charging) "
        "VALUES (1, '2026-09-25T10:30:00+00:00', 60, 1)")
    store._conn.execute("UPDATE charges SET started_at='2026-09-25T10:00:00+00:00' WHERE id=?", (active,))
    store._conn.commit()

    client = TestClient(main.app)
    charges_page = client.get('/charges')
    assert charges_page.status_code == 200
    assert 'event.target === this && this.querySelector' in charges_page.text
    live_before = client.get('/api/charging-live')
    assert live_before.status_code == 200
    assert f'id="place-{active}"' in live_before.text

    # Assign place while charge is still open
    r = client.post(f'/api/charges/{active}/place', data=dict(place_id=pid))
    assert r.status_code == 200
    assert 'Casa' in r.text
    assert f'id="live-charge-cost-{active}"' in r.text
    assert 'hx-swap-oob="true"' in r.text
    assert row(store, active)['charging_place_id'] == pid
    assert row(store, active)['location_type'] == 'HOME'

    session = W.open_charge()
    assert session['charging_place_name'] == 'Casa'
    assert session['live_energy_kwh'] > 0
    assert session['live_cost'] == round(session['live_energy_kwh'] * .25, 2)

    # Clear place on open charge, then re-assign it
    r_clear = client.post(f'/api/charges/{active}/place', data=dict(place_id=''))
    assert r_clear.status_code == 200
    assert row(store, active)['charging_place_id'] is None
    W.assign_charging_place(active, pid)

    # When the charge later finishes, the manually chosen place is preserved and priced
    store.finalize_charge(active, frame(soc=70, latitude=45, longitude=9), max_power_kw=3)
    fin = row(store, active)
    assert fin['charging_place_id'] == pid
    assert fin['location_type'] == 'HOME'
    assert fin['cost'] == round(fin['energy_added_kwh'] * .25, 2)


# A merged charge used to refuse a place outright ('unmerge first') — cascading the snapshot to
# every piece, the same way a type re-tag already does, is no riskier and spares the round trip.
def test_assigning_a_place_to_a_merged_group_applies_to_every_piece(store):
    pid=place(store,name='Office')
    store._conn.execute("UPDATE charging_places SET charge_type='AC' WHERE id=?",(pid,));store._conn.commit()
    a=closed(store);b=closed(store)
    store._conn.execute('UPDATE charges SET merged_into_id=? WHERE id=?',(a,b));store._conn.commit()
    W.assign_charging_place(a,pid)
    assert row(store,a)['charging_place_name']==row(store,b)['charging_place_name']=='Office'
    assert row(store,a)['location_type']==row(store,b)['location_type']=='AC'


def test_assigning_from_the_child_id_cascades_to_the_parent_too(store):
    pid=place(store)
    a=closed(store);b=closed(store)
    store._conn.execute('UPDATE charges SET merged_into_id=? WHERE id=?',(a,b));store._conn.commit()
    W.assign_charging_place(b,pid)          # b is the CHILD
    assert row(store,a)['charging_place_id']==row(store,b)['charging_place_id']==pid


def test_clearing_a_place_on_a_merged_group_clears_every_piece(store):
    pid=place(store)
    a=closed(store);b=closed(store)
    store._conn.execute('UPDATE charges SET merged_into_id=? WHERE id=?',(a,b));store._conn.commit()
    W.assign_charging_place(a,pid)
    W.assign_charging_place(a,0)
    assert row(store,a)['charging_place_id'] is None
    assert row(store,b)['charging_place_id'] is None


def test_schema_is_repeatable_and_does_not_classify_history(store):
    cid=closed(store);before=row(store,cid)
    place(store)
    ensure_schema(store._conn);ensure_schema(store._conn)
    assert row(store,cid)==before


@pytest.mark.parametrize('args',[('',45,9,100,.3),('X',float('nan'),9,100,.3),
 ('X',45,9,0,.3),('X',45,9,100,-1),('X',45,9,100,float('inf'))])
def test_validation(args):
    with pytest.raises(ValueError):P.validate(*args)


def test_validate_rejects_an_unknown_charge_type():
    with pytest.raises(ValueError):P.validate('X',45,9,100,.3,'BOGUS')


def test_validate_defaults_charge_type_to_home():
    assert P.validate('X',45,9,100,.3)[-1]=='HOME'


# A place types its own charges instead of always landing on HOME (disc #288 scoped v1 to
# private "second home" places) — a public AC point or a free municipal charger you use often
# can be typed and priced without confirming it by hand every time.
def test_place_type_is_written_on_auto_match(store):
    pid=place(store)
    store._conn.execute("UPDATE charging_places SET charge_type='AC' WHERE id=?",(pid,));store._conn.commit()
    cid=store.create_charge(1,frame())
    assert row(store,cid)['location_type']=='AC'


def test_place_type_is_written_on_manual_assignment(store):
    pid=place(store)
    store._conn.execute("UPDATE charging_places SET charge_type='HPC' WHERE id=?",(pid,));store._conn.commit()
    cid=closed(store)
    W.assign_charging_place(cid,pid)
    assert row(store,cid)['location_type']=='HPC'


def test_place_type_defaults_to_home_for_a_place_saved_without_one(store):
    pid=place(store)  # the place() helper's own INSERT omits charge_type on purpose
    assert store._conn.execute('SELECT charge_type FROM charging_places WHERE id=?',
                               (pid,)).fetchone()[0]=='HOME'


def test_costs_page_and_picker_render_and_save_is_vehicle_scoped(store):
    from starlette.testclient import TestClient
    import main
    W.set_setting('setup_complete','1')
    client=TestClient(main.app)
    payload=dict(vehicle_id=1,name='Weekend',latitude=46,longitude=9,radius_m=100,rate=.25,enabled='on')
    r=client.post('/api/settings/charging-places',data=payload,follow_redirects=False)
    assert r.status_code==303
    assert 'Weekend' in client.get('/costs').text
    cid=closed(store)
    assert 'Weekend' in client.get(f'/api/charges/{cid}/place').text
    pid=place(store,vehicle=2)
    assert client.post('/api/settings/charging-places',data=dict(payload,id=pid)).status_code==400


# Assigning a place used to answer with `HX-Refresh` — a full page reload that lost whatever
# day/tab was open just to redraw a few kB of HTML. It now redraws the place line and
# (out-of-band) the type badge, same as /type, /cost and /free already do.
def test_assigning_a_place_redraws_in_place_instead_of_reloading_the_page(store):
    from starlette.testclient import TestClient
    import main
    W.set_setting('setup_complete','1')
    pid=place(store,name='Ufficio')
    store._conn.execute("UPDATE charging_places SET charge_type='AC' WHERE id=?",(pid,));store._conn.commit()
    cid=closed(store)
    client=TestClient(main.app)
    r=client.post(f'/api/charges/{cid}/place',data=dict(place_id=pid))
    assert r.status_code==200
    assert 'HX-Refresh' not in r.headers
    assert 'Ufficio' in r.text
    assert f'id="charge-type-{cid}"' in r.text
    assert 'hx-swap-oob="true"' in r.text
    assert row(store,cid)['location_type']=='AC'


def test_finalize_uses_snapshot_after_meter_validation_and_preserves_manual(store):
    place(store)
    cid=store.create_charge(1,frame())
    store._conn.execute("UPDATE charges SET started_at='2026-09-25T10:00:00+00:00' WHERE id=?",(cid,));store._conn.commit()
    store.finalize_charge(cid,frame(soc=60),max_power_kw=3)
    r=row(store,cid)
    assert r['cost']==round(r['energy_added_kwh']*.3,2)
    cid=store.create_charge(1,frame())
    store._conn.execute("UPDATE charges SET started_at='2026-09-25T10:00:00+00:00',cost=5,cost_manual=1 WHERE id=?",(cid,));store._conn.commit()
    store.finalize_charge(cid,frame(soc=60),max_power_kw=3)
    assert row(store,cid)['cost']==5


def test_removing_place_uses_existing_tariff_without_touching_manual_total(store):
    place(store);cid=closed(store,cost=8,cost_manual=1)
    W.assign_charging_place(cid,0)
    assert row(store,cid)['charging_place_rate'] is None
    assert row(store,cid)['cost']==8


def test_totals_are_per_vehicle_and_include_manual_cost(store):
    place(store);cid=closed(store,cost=8,cost_manual=1)
    store._conn.execute("INSERT INTO charges(vehicle_id,ended_at,cost,charging_place_id,charging_place_name) VALUES (2,'2026-09-26',999,1,'Home')");store._conn.commit()
    totals=W.charging_places_context()['charging_place_totals']
    assert totals==[dict(name='Home',sessions=1,cost=8,unpriced=0)]


def test_a_stale_form_cannot_save_a_place_on_another_car(store):
    with pytest.raises(ValueError):
        W.save_charging_place(dict(vehicle_id=2,name='Home',latitude=45,longitude=9,radius_m=100,rate=.2))
    assert W.charging_places_context()['charging_places']==[]


def test_different_place_snapshots_cannot_be_merged(store):
    a=place(store);cid=closed(store)
    store._conn.execute('UPDATE charging_places SET rate=.6 WHERE id=?',(a,));store._conn.commit()
    other=closed(store)
    assert W.merge_charges(cid,other)['error']=='different_charging_place'


def test_free_charge_remains_free_when_a_place_is_assigned(store):
    pid=place(store,lat=46);cid=closed(store,location_type='FREE',cost=0)
    W.assign_charging_place(cid,pid)
    assert row(store,cid)['cost']==0
    assert row(store,cid)['is_free']==1


@pytest.mark.parametrize('group_field',['cost_manual','gross_kwh'])
def test_group_total_does_not_mark_children_unpriced(store,group_field):
    place(store)
    parent=closed(store,cost=8,**{group_field:1})
    closed(store,cost=None,merged_into_id=parent)
    totals=W.charging_places_context()['charging_place_totals']
    assert totals[0]['cost']==8
    assert totals[0]['unpriced']==0


def test_missing_gps_falls_back_to_same_odometer_position_and_trip(store):
    pid=place(store)
    # Position at a DIFFERENT odometer must NOT be used
    store._conn.execute(
        "INSERT INTO positions (vehicle_id, recorded_at, latitude, longitude, odometer_km) "
        "VALUES (1, '2026-09-25T09:00:00+00:00', 45.0, 9.0, 990)")
    store._conn.commit()
    cid_miss=store.create_charge(1,frame(latitude=0,longitude=0,odometer_km=1000))
    assert row(store,cid_miss)['charging_place_id'] is None

    # Position at SAME odometer (within 1 km) IS used and saved onto the charge
    store._conn.execute(
        "INSERT INTO positions (vehicle_id, recorded_at, latitude, longitude, odometer_km) "
        "VALUES (1, '2026-09-25T09:55:00+00:00', 45.0, 9.0, 1000)")
    store._conn.commit()
    cid_hit=store.create_charge(1,frame(latitude=0,longitude=0,odometer_km=1000.4))
    r=row(store,cid_hit)
    assert r['charging_place_id']==pid
    assert r['location_type']=='HOME'
    assert (r['latitude'],r['longitude'])==(45.0,9.0)

    # Also falls back to trips.end_lat/end_lon when positions has no matching row
    store._conn.execute("DELETE FROM positions")
    store._conn.execute(
        "INSERT INTO trips (vehicle_id, started_at, ended_at, end_lat, end_lon, end_odometer_km) "
        "VALUES (1, '2026-09-25T09:30:00+00:00', '2026-09-25T09:50:00+00:00', 45.0, 9.0, 1005)")
    store._conn.commit()
    cid_trip=store.create_charge(1,frame(latitude=None,longitude=None,odometer_km=1005))
    assert row(store,cid_trip)['charging_place_id']==pid


def test_finalize_charge_backfills_gps_and_matches_place(store):
    pid=place(store)
    # Charge starts in a garage with no GPS and no prior position
    cid=store.create_charge(1,frame(latitude=0,longitude=0,odometer_km=1000))
    assert row(store,cid)['charging_place_id'] is None
    store._conn.execute("UPDATE charges SET started_at='2026-09-25T10:00:00+00:00' WHERE id=?",(cid,))
    store._conn.commit()
    # By the time the charge finishes, GPS has a valid fix at Home
    store.finalize_charge(cid,frame(soc=60,latitude=45.0,longitude=9.0,odometer_km=1000),max_power_kw=3)
    r=row(store,cid)
    assert (r['latitude'],r['longitude'])==(45.0,9.0)
    assert r['charging_place_id']==pid
    assert r['location_type']=='HOME'
    assert r['cost']==round(r['energy_added_kwh']*.3,2)


def test_current_car_position_and_reapply_endpoint(store):
    from starlette.testclient import TestClient
    import main
    W.set_setting('setup_complete','1')
    store._conn.execute(
        "INSERT INTO positions (vehicle_id, recorded_at, latitude, longitude, odometer_km) "
        "VALUES (1, '2026-09-25T10:00:00+00:00', 45.123456, 9.654321, 1000)")
    store._conn.commit()
    ctx=W.charging_places_context()
    assert ctx['current_car_position']=={'latitude':45.123456,'longitude':9.654321}

    # Create two past unclassified AC charges (one with coords, one with 0,0 + same-odo fallback)
    # plus one DC charge and one already-classified charge that must NOT be touched.
    store._conn.execute(
        "INSERT INTO charges (vehicle_id, started_at, ended_at, energy_added_kwh, latitude, longitude, charge_type, odometer_km) "
        "VALUES (1,'2026-09-25T08:00:00+00:00','2026-09-25T09:00:00+00:00',10,45.123456,9.654321,'AC',995)")
    c1=store._conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    store._conn.execute(
        "INSERT INTO charges (vehicle_id, started_at, ended_at, energy_added_kwh, latitude, longitude, charge_type, odometer_km) "
        "VALUES (1,'2026-09-25T10:05:00+00:00','2026-09-25T11:00:00+00:00',20,0,0,'AC',1000)")
    c2=store._conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    store._conn.execute(
        "INSERT INTO charges (vehicle_id, started_at, ended_at, energy_added_kwh, latitude, longitude, charge_type, odometer_km) "
        "VALUES (1,'2026-09-25T12:00:00+00:00','2026-09-25T12:30:00+00:00',30,45.123456,9.654321,'DC',1010)")
    c_dc=store._conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    store._conn.commit()

    pid=place(store,name='Casa',lat=45.123456,rate=.25)
    store._conn.execute("UPDATE charging_places SET longitude=9.654321 WHERE id=?",(pid,))
    store._conn.commit()

    client=TestClient(main.app)
    page=client.get('/costs')
    assert 'use-car-pos-btn' in page.text
    assert 'api/settings/charging-places/reapply' in page.text

    res=client.post('/api/settings/charging-places/reapply',follow_redirects=False)
    assert res.status_code==303
    assert 'reapplied=2' in res.headers['location']
    assert row(store,c1)['location_type']=='HOME'
    assert row(store,c1)['cost']==2.5
    assert row(store,c2)['location_type']=='HOME'
    assert row(store,c2)['cost']==5.0
    assert (row(store,c2)['latitude'],row(store,c2)['longitude'])==(45.123456,9.654321)
    assert row(store,c_dc)['location_type'] is None

