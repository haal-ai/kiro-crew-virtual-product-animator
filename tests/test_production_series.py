"""Retain production-only catalog and series behavior using temporary data."""
import datetime as dt
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

from backend import catalog, db, planner
from test_vpa import _channel, paris


def item(slug, *, series=None, priority=50, date='2026-01-01', **more):
    return dict(id=slug, stream='kiro-crew', title=slug, kind='other',
                url='https://example.com/content/' + slug, summary='Synthetic example',
                how_it_works='Uses a documented local workflow.', series=series,
                priority=priority, date=date, **more)


def test_series_column_migrates_old_database_without_losing_saved_state(tmp_path):
    path = tmp_path / 'test.db'
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute('ALTER TABLE items DROP COLUMN series')
        conn.execute("INSERT INTO items(slug,stream,kind,title,status,package,url) VALUES(?,?,?,?,?,?,?)",
                     ('retained','legacy-topic','other','Retained content','ready','{}','https://example.com/retained'))
        db.set_setting(conn, 'example-state', {'keep': True})
    db.init_db(path)
    db.init_db(path)
    with db.get_db(path) as conn:
        row = dict(conn.execute('SELECT * FROM items').fetchone())
        assert row['series'] is None and row['status'] == 'ready' and row['package'] == '{}'
        assert row['url'] == 'https://example.com/retained'
        assert db.get_setting(conn, 'example-state') == {'keep': True}
        assert 'legacy-topic' in db.active_streams(conn)


def seed_series(conn, restricted=False):
    channel = _channel(conn, 'Example channel', streams=['kiro-crew'])
    rows = [item('part-one', series='Example Course', date='2026-01-01'),
            item('part-two', series='Example Course', priority=1, date='2026-01-02',
                 **({'channels':[999]} if restricted else {})),
            item('priority-one-off', priority=999)]
    if not restricted:
        rows.append(item('part-three', series='Example Course', priority=998, date='2026-01-03'))
    assert catalog.import_items(conn, rows)['added'] == len(rows)
    first = next(i for i in planner.load_items(conn) if i['slug'] == 'part-one')
    message = planner._message_for(conn, first)
    conn.execute("INSERT INTO deliveries(message_id,channel_id,planned_at,status) VALUES(?,?,?,'posted')",
                 (message, channel, '2026-10-02T07:30:00Z'))
    return channel


def test_series_continues_in_order_before_priority_items_and_keeps_review(tmp_path):
    path = tmp_path / 'test.db'
    db.init_db(path)
    with db.get_db(path) as conn:
        seed_series(conn)
        result = planner.build_plan(conn, dt.date(2026,10,5), 2, now=paris(2026,10,4,12))
        assert [p['item'] for p in result['deliveries']] == ['part-two','part-three']
        assert conn.execute("SELECT COUNT(*) FROM deliveries WHERE status='posted'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE status='approved'").fetchone()[0] == 0
        assert conn.execute("SELECT DISTINCT series FROM items WHERE series IS NOT NULL").fetchone()[0] == 'example-course'


def test_series_continuation_respects_item_channel_restrictions(tmp_path):
    path = tmp_path / 'test.db'
    db.init_db(path)
    with db.get_db(path) as conn:
        seed_series(conn, restricted=True)
        result = planner.build_plan(conn, dt.date(2026,10,5), 1, now=paris(2026,10,4,12))
        assert [p['item'] for p in result['deliveries']] == ['priority-one-off']


def test_local_import_cli_keeps_published_fields_and_accepts_stdin(tmp_path, capsys):
    path = tmp_path / 'test.db'
    db.init_db(path)
    init, connect = db.init_db, db.get_db
    spec = importlib.util.spec_from_file_location('vpa_add_item', Path(__file__).resolve().parents[1]/'scripts/add_item.py')
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    source = tmp_path / 'items.json'
    source.write_text(json.dumps({'items':[item('example',series='Example Course')]}))
    with patch.object(cli.db,'init_db',side_effect=lambda: init(path)), patch.object(cli.db,'get_db',side_effect=lambda *args, **kwargs: connect(path)):
        assert cli.main([str(source)]) == 0
        with connect(path) as conn:
            conn.execute("UPDATE items SET status='ready',package='{}',url='https://example.com/published'")
        with patch('sys.stdin', io.StringIO(json.dumps(item('example',series='Updated Course')))):
            assert cli.main(['-']) == 0
    with connect(path) as conn:
        row = dict(conn.execute('SELECT * FROM items').fetchone())
        assert row['series'] == 'updated-course' and row['status'] == 'ready'
        assert row['package'] == '{}' and row['url'] == 'https://example.com/published'
    assert 'updated' in capsys.readouterr().out
