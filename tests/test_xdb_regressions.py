import csv
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

REPO_ROOT = Path(__file__).resolve().parents[1]
XDB_SCRIPT = REPO_ROOT / "XDB.py"


def import_xdb():
    sys.path.insert(0, str(REPO_ROOT))
    try:
        import XDB
    finally:
        sys.path.pop(0)
    return XDB


def run_xdb(*args):
    return subprocess.run(
        [sys.executable, str(XDB_SCRIPT), *args],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=True,
    )


def write_rows(path, rows):
    if path.suffix == ".csv":
        with path.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerows(rows)
    else:
        wb = Workbook()
        wb.active.title = "Sheet1"
        for row in rows:
            wb.active.append(row)
        wb.save(path)
        wb.close()


def import_chunks(source, db_path, *options, chunk_size=2):
    return run_xdb(
        str(source), "--db-type", "sqlite", "--sqlite-path", str(db_path),
        "--target-table", "dest", "--workers", "2", "--chunk-size", str(chunk_size), "--quiet",
        *options,
    )


class XDBRegressionTests(unittest.TestCase):
    def test_csv_blank_lines_do_not_bypass_text_unique_constraints(self):
        for size, last, seed in ((99, 124, "124"), (2, 123, "seed"), (1, 124, "124")):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.csv"
                db_path = Path(tmp) / "dest.db"
                source.write_text(f"code,label\n123,first\n\n{last},last\n", encoding="utf-8")
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute("CREATE TABLE dest(code TEXT UNIQUE, label TEXT)")
                    conn.execute("INSERT INTO dest VALUES(?, 'original')", (seed,))
                    conn.commit()
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    import_chunks(source, db_path, "--mode", "append", chunk_size=size)
                self.assertIn("UNIQUE constraint failed: dest.code", failure.exception.stdout)
                with closing(sqlite3.connect(db_path)) as conn:
                    self.assertEqual(conn.execute("SELECT * FROM dest").fetchall(), [(seed, "original")])

    def test_csv_blank_lines_precede_headers_and_do_not_coerce_transforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            source.write_bytes(b'\xef\xbb\xbf\r\n   \r\ncode,label\r\n123,"first\r\n\r\nline"\r\n\r\n124,last\r\n')
            import_chunks(source, db_path, "--csv-encoding", "utf-8",
                          "--column-transform", "Sheet1:code:prefix:C-", chunk_size=99)
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT code, label FROM dest ORDER BY id").fetchall()
            self.assertEqual(rows, [("C-123", "first  line"), ("C-124", "last")])

    def test_csv_blank_leading_line_with_and_without_headers(self):
        for header in (True, False):
            with self.subTest(header=header), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.csv"
                db_path = Path(tmp) / "dest.db"
                source.write_text("\n" + ("seq,v\n" if header else "") + 'a,first\n"   ",\nb,last\n', encoding="utf-8")
                import_chunks(source, db_path, *([] if header else ["--csv-no-header"]), chunk_size=1)
                with closing(sqlite3.connect(db_path)) as conn:
                    columns = [col[1] for col in conn.execute("PRAGMA table_info(dest)")]
                    rows = conn.execute("SELECT * FROM dest ORDER BY id").fetchall()
                self.assertEqual(columns[1:], ["seq", "v"] if header else ["Column_1", "Column_2"])
                self.assertEqual(rows, [(1, "a", "first"), (2, "   ", None), (3, "b", "last")])

    def test_csv_blank_input_cannot_drop_existing_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            source.write_text("\n   \n\n", encoding="utf-8")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executescript("CREATE TABLE dest(code TEXT); INSERT INTO dest VALUES('original');")
            with self.assertRaises(subprocess.CalledProcessError):
                import_chunks(source, db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT code FROM dest").fetchall(), [("original",)])

    def test_csv_row_fallback_applies_each_transform_once(self):
        XDB = import_xdb()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            source.write_text("code,label\n123,first\n\n124,last\n", encoding="utf-8")
            info = XDB.get_csv_info(str(source), chunk_size=99)
            props = {**info["csv_props"], "window": info["chunk_windows"][0]}
            args = (0, str(source), "Sheet1", 1, 99, info["headers"], [], "csv", props,
                    {"code": "prefix:C-", "label": "suffix:!"})
            expected = (0, [("C-123", "first!"), ("C-124", "last!")], None)
            self.assertEqual(XDB.process_chunk(args), expected)
            with patch.object(XDB.pd.DataFrame, "select_dtypes", side_effect=RuntimeError("fallback")):
                self.assertEqual(XDB.process_chunk(args), expected)

    def test_csv_chunks_count_quoted_multiline_fields_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            write_rows(source, [["seq", "label"], [1, "a\nb"], [2, "c"], [3, "d"], [4, "e"]])
            import_chunks(source, db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT seq, label FROM dest ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "a b"), (2, "c"), (3, "d"), (4, "e")])

    def test_csv_chunks_skip_blank_records_without_repeating_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            source.write_text("1|'a|b'\n\n\n2|c\n3|d\n   \n4|e\n", encoding="utf-8")
            import_chunks(
                source, db_path, "--csv-no-header", "--csv-separator", "|",
                "--csv-quotechar", "'", "--csv-encoding", "utf-8",
            )
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT Column_1, Column_2 FROM dest ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "a|b"), (2, "c"), (3, "d"), (4, "e")])

    def test_csv_chunks_do_not_truncate_short_records_after_a_long_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            long_value = "x" * 5300
            rows = [[i, long_value if i <= 1000 else "tail"] for i in range(1, 1628)]
            write_rows(source, [["seq", "label"], *rows])
            import_chunks(source, db_path, chunk_size=250)
            with closing(sqlite3.connect(db_path)) as conn:
                seq = [row[0] for row in conn.execute("SELECT seq FROM dest ORDER BY id")]
            self.assertEqual(seq, list(range(1, 1628)))

    def test_csv_chunks_roll_back_when_late_record_has_extra_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            rows = [[i, "ok"] for i in range(1, 105)]
            write_rows(source, [["seq", "label"], *rows, [105, "bad", "extra"]])
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executescript("CREATE TABLE dest(seq INTEGER, label TEXT); INSERT INTO dest VALUES(0, 'seed');")

            with self.assertRaises(subprocess.CalledProcessError) as failure:
                import_chunks(source, db_path, "--mode", "append", chunk_size=50)
            self.assertIn("处理块 2 失败", failure.exception.stdout)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM dest").fetchall(), [(0, "seed")])

    def test_csv_extra_fields_never_replace_or_partially_append_to_existing_table(self):
        cases = (
            ("append", 2, True, "001,first\n002,second\n003,third,extra\n"),
            ("overwrite", 3, True, "001,first\n002,second\n003,third,extra\n"),
            ("overwrite", 1, True, "003,third,extra\n001,first\n"),
            ("overwrite", 2, False, "001,first\n002,second\n003,third,extra\n"),
        )
        for mode, size, header, rows in cases:
            with self.subTest(mode=mode, size=size, header=header), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.csv"
                db_path = Path(tmp) / "dest.db"
                source.write_text(("code,label\n" if header else "") + rows, encoding="utf-8")
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.executescript("CREATE TABLE dest(code TEXT UNIQUE, label TEXT);"
                                       "INSERT INTO dest VALUES('003', 'original');")
                options = [] if header else ["--csv-no-header"]
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    import_chunks(source, db_path, "--mode", mode, *options, chunk_size=size)
                self.assertIn("3 个字段", failure.exception.stdout)
                with closing(sqlite3.connect(db_path)) as conn:
                    self.assertEqual(conn.execute("SELECT * FROM dest").fetchall(), [("003", "original")])

    def test_csv_extra_fields_check_allows_quoted_delimiters_and_short_records(self):
        for size in (2, 3):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.csv"
                db_path = Path(tmp) / "dest.db"
                source.write_text('code,label\n001,first\n002,second\n003,"third,extra"\n004\n', encoding="utf-8")
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute("CREATE TABLE dest(code TEXT UNIQUE, label TEXT)")
                import_chunks(source, db_path, "--mode", "append", chunk_size=size)
                with closing(sqlite3.connect(db_path)) as conn:
                    rows = conn.execute("SELECT * FROM dest ORDER BY rowid").fetchall()
                self.assertEqual(rows, [("001", "first"), ("002", "second"), ("003", "third,extra"), ("004", None)])

    def test_numeric_chunks_preserve_integer_values_and_order(self):
        for suffix, options in (("csv", ()), ("xlsx", ("--mapping", "Sheet1:amount=amount,seq=seq"))):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                db_path = Path(tmp) / "dest.db"
                write_rows(source, [
                    ["seq", "amount"],
                    [1, 10],
                    [2, 20],
                    ["9007199254740993", 1.25],
                    ["9007199254740995", 2.25],
                    [5, 50],
                ])
                import_chunks(source, db_path, *options)
                with closing(sqlite3.connect(db_path)) as conn:
                    rows = conn.execute("SELECT seq, typeof(seq), amount FROM dest ORDER BY id").fetchall()

                self.assertEqual(rows, [
                    (1, "integer", 10.0),
                    (2, "integer", 20.0),
                    (9007199254740993, "integer", 1.25),
                    (9007199254740995, "integer", 2.25),
                    (5, "integer", 50.0),
                ])

    def test_numeric_chunks_keep_large_integers_exact_when_the_column_has_gaps(self):
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                db_path = Path(tmp) / "dest.db"
                write_rows(source, [
                    ["seq", "code", "amount"],
                    [1, "9007199254740993", "1e20"],
                    [2, None, None],
                    [3, "-9007199254740995", "-2.5E-2"],
                    [4, None, None],
                ])
                import_chunks(source, db_path)
                with closing(sqlite3.connect(db_path)) as conn:
                    rows = conn.execute("SELECT code, typeof(code), amount FROM dest ORDER BY id").fetchall()
                self.assertEqual(rows, [
                    (9007199254740993, "integer", 1e20),
                    (None, "null", None),
                    (-9007199254740995, "integer", -0.025),
                    (None, "null", None),
                ])

    def test_numeric_chunks_roll_back_on_existing_integer_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            write_rows(source, [["seq"], [1], [2], [3], [4], [5]])
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executescript("CREATE TABLE dest(seq INTEGER UNIQUE); INSERT INTO dest VALUES(3);")

            with self.assertRaises(subprocess.CalledProcessError) as failure:
                import_chunks(source, db_path, "--mode", "append")
            self.assertIn("UNIQUE constraint failed: dest.seq", failure.exception.stdout)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT seq FROM dest").fetchall(), [(3,)])

    def test_sqlite_padded_integer_conflict_rolls_back_across_chunks(self):
        for suffix in ("csv", "xlsx"):
            for size in (1, 2, 99):
                with self.subTest(suffix=suffix, size=size), tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / f"source.{suffix}"
                    db_path = Path(tmp) / "dest.db"
                    write_rows(source, [
                        ["label", "original"], ["first", "17"], ["second", "18"],
                        ["gap", None], ["last", "000000000000000123"],
                    ])
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.executescript("CREATE TABLE dest(code INTEGER UNIQUE, label TEXT);"
                                           "INSERT INTO dest VALUES(123, 'seed');")
                    with self.assertRaises(subprocess.CalledProcessError) as failure:
                        import_chunks(source, db_path, "--mode", "append", "--mapping",
                                      "Sheet1:original=code,label=label", chunk_size=size)
                    self.assertIn("UNIQUE constraint failed: dest.code", failure.exception.stdout)
                    with closing(sqlite3.connect(db_path)) as conn:
                        self.assertEqual(conn.execute("SELECT * FROM dest").fetchall(), [(123, "seed")])

    def test_sqlite_integer_target_keeps_padded_integers_beside_decimals(self):
        for suffix in ("csv", "xlsx"):
            for size in (1, 99):
                with self.subTest(suffix=suffix, size=size), tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / f"source.{suffix}"
                    db_path = Path(tmp) / "dest.db"
                    write_rows(source, [
                        ["code"], ["000000000000000123"], ["3.25"], ["009007199254740993"],
                        ["-2.5e-3"], ["-000000000000000123"], ["1.25e2"],
                    ])
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.executescript("CREATE TABLE dest(code INTEGER UNIQUE); INSERT INTO dest VALUES(120);")
                    import_chunks(source, db_path, "--mode", "append", chunk_size=size)
                    with closing(sqlite3.connect(db_path)) as conn:
                        rows = conn.execute("SELECT code, typeof(code) FROM dest ORDER BY rowid").fetchall()
                    self.assertEqual(rows, [
                        (120, "integer"), (123, "integer"), (3.25, "real"),
                        (9007199254740993, "integer"), (-0.0025, "real"),
                        (-123, "integer"), (125, "integer"),
                    ])

    def test_sqlite_integer_target_keeps_large_integers_in_a_mixed_column(self):
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                db_path = Path(tmp) / "dest.db"
                write_rows(source, [
                    ["amount", "label"],
                    ["9007199254740993", "exact"],
                    ["3.25", "small"],
                    ["-9007199254740995", "negative"],
                    ["-2.5e-3", "scientific"],
                ])
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute("CREATE TABLE dest(code INTEGER, label TEXT)")
                import_chunks(source, db_path, "--mode", "append", "--mapping",
                              "Sheet1:label=label,amount=code", chunk_size=99)
                with closing(sqlite3.connect(db_path)) as conn:
                    rows = conn.execute("SELECT code, typeof(code) FROM dest ORDER BY rowid").fetchall()
                self.assertEqual(rows, [
                    (9007199254740993, "integer"),
                    (3.25, "real"),
                    (-9007199254740995, "integer"),
                    (-0.0025, "real"),
                ])

    def test_numeric_chunks_preserve_unsigned_values_in_inferred_text_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            write_rows(source, [["seq", "code"], [1, "9223372036854775808"], [2, "9223372036854775809"]])
            import_chunks(source, db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT code FROM dest ORDER BY id").fetchall()
            self.assertEqual(rows, [("9223372036854775808",), ("9223372036854775809",)])

    def test_sqlite_type_inference_requires_at_least_95_percent(self):
        XDB = import_xdb()
        for count, total, expected in (
            (1, 2, "TEXT"), (18, 19, "TEXT"), (19, 20, "INTEGER"),
            (19, 21, "TEXT"), (20, 21, "INTEGER"), (95, 101, "TEXT"),
        ):
            with self.subTest(count=count, total=total):
                sample = [["000134"]] * count + [["AZ5"]] * (total - count)
                self.assertEqual(XDB.detect_column_types(sample, ["code"]), [expected])

    def test_sqlite_inferred_text_keeps_distinct_integer_spellings_after_skipping_gaps(self):
        for suffix in ("csv", "xlsx"):
            for count, mapped, size in ((19, False, 99), (20, True, 2)):
                with self.subTest(suffix=suffix, count=count), tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / f"source.{suffix}"
                    db_path = Path(tmp) / "dest.db"
                    values = ["000134", "134", *map(str, range(200, 200 + count - 2)), "AZ5", None, None]
                    rows = [["tag", "original" if mapped else "code", "qty"]]
                    for i, value in enumerate(values):
                        rows.append([f"r{i}", value, "000135" if i == 0 else value])
                    options = ("--mode", "append", "--mapping", "Sheet1:qty=qty,original=code") if mapped else ()
                    write_rows(source, rows)
                    import_chunks(source, db_path, *options, chunk_size=size)
                    with closing(sqlite3.connect(db_path)) as conn:
                        types = {col[1]: col[2] for col in conn.execute("PRAGMA table_info(dest)")}
                        saved = conn.execute("SELECT code, qty FROM dest ORDER BY rowid").fetchall()
                    self.assertEqual((types["code"], types["qty"]), ("TEXT", "INTEGER"))
                    self.assertEqual([row[0] for row in saved], values)
                    self.assertEqual(saved[:2], [("000134", 135), ("134", 134)])
                    self.assertEqual(saved[-3:], [("AZ5", "AZ5"), (None, None), (None, None)])

    def test_sqlite_legacy_text_compares_values_after_integer_affinity(self):
        # 每列 40 个非空样本，38 个可识别为整数。旧版将两个空值也计入分母。
        pairs = {
            "decimal": ("000134", "134.0", "TEXT"),
            "scientific": ("000134", "1.34e2", "TEXT"),
            "fraction": ("000134", "134.25", "INTEGER"),
            "different": ("000134", "1.341e2", "INTEGER"),
            "literal": ("000134", "134x", "INTEGER"),
            "adjacent": ("9007199254740993", "9007199254740992.0", "INTEGER"),
            "rounded": ("9007199254740992", "9007199254740993.0", "TEXT"),
        }
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                db_path = Path(tmp) / "dest.db"
                columns = [
                    [first, *map(str, range(301, 338)), "AZ5", last, None, None]
                    for first, last, _ in pairs.values()
                ]
                rows = [[*pairs, "tag"]]
                rows.extend([*row, f"r{i}"] for i, row in enumerate(zip(*columns)))
                write_rows(source, rows)
                import_chunks(source, db_path, chunk_size=99)
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.row_factory = sqlite3.Row
                    types = {col[1]: col[2] for col in conn.execute("PRAGMA table_info(dest)")}
                    saved = conn.execute("SELECT * FROM dest ORDER BY id").fetchall()
                self.assertEqual(len(saved), 42)
                for name, (first, last, expected) in pairs.items():
                    with self.subTest(column=name):
                        self.assertEqual(types[name], expected)
                        if expected == "TEXT":
                            self.assertEqual((saved[0][name], saved[39][name]), (first, last))
                        else:
                            self.assertNotEqual(saved[0][name], saved[39][name])
                self.assertEqual((saved[39]["fraction"], saved[39]["different"]), (134.25, 134.1))
                self.assertEqual(saved[39]["literal"], "134x")
                self.assertEqual((saved[0]["adjacent"], saved[39]["adjacent"]), (9007199254740993, 9007199254740992))

    def test_sqlite_keeps_numeric_samples_without_legacy_text_loss(self):
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                db_path = Path(tmp) / "dest.db"
                codes = ["000134", "134", *map(str, range(200, 218))]
                one_gap = [*codes[:-1], "AZ5", None]
                no_gap = [*codes, "AZ5"]
                # 首读为浮点列，整数精度重读产生的字符串不能用来认定旧列为文本。
                numbers = ["9007199254740993", "09007199254740993", *range(16), None, None, None]
                rows = [["code", "other", "number"], *zip(one_gap, no_gap, numbers)]
                write_rows(source, rows)
                import_chunks(source, db_path, chunk_size=99)
                with closing(sqlite3.connect(db_path)) as conn:
                    types = {col[1]: col[2] for col in conn.execute("PRAGMA table_info(dest)")}
                    saved = conn.execute("SELECT code, other, number FROM dest ORDER BY id LIMIT 2").fetchall()
                self.assertEqual([types[c] for c in ("code", "other", "number")], ["INTEGER"] * 3)
                self.assertEqual(saved, [(134, 134, 9007199254740993)] * 2)

    def test_sqlite_sparse_mixed_codes_keep_leading_zeros_across_chunks(self):
        for suffix in ("csv", "xlsx"):
            for size in (1, 99):
                with self.subTest(suffix=suffix, size=size), tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / f"source.{suffix}"
                    db_path = Path(tmp) / "dest.db"
                    write_rows(source, [
                        ["code", "other", "qty", "amount"],
                        ["000134", "000134", 1, 1.25],
                        ["AZ5", "134", 2, 2.5],
                        [None, "AZ5", 3, 3.75],
                    ])
                    import_chunks(source, db_path, chunk_size=size)
                    with closing(sqlite3.connect(db_path)) as conn:
                        types = {col[1]: col[2] for col in conn.execute("PRAGMA table_info(dest)")}
                        rows = conn.execute("SELECT code, other, qty, amount FROM dest ORDER BY id").fetchall()
                    self.assertEqual([types[c] for c in ("code", "other", "qty", "amount")],
                                     ["TEXT", "TEXT", "INTEGER", "REAL"])
                    self.assertEqual(rows, [
                        ("000134", "000134", 1, 1.25),
                        ("AZ5", "134", 2, 2.5),
                        (None, "AZ5", 3, 3.75),
                    ])

    def test_sqlite_text_columns_keep_spelling_and_missing_values_across_chunks(self):
        for suffix in ("csv", "xlsx"):
            for size in (1, 99):
                with self.subTest(suffix=suffix, size=size), tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / f"source.{suffix}"
                    db_path = Path(tmp) / "dest.db"
                    write_rows(source, [
                        ["code", "serial", "amount"],
                        ["000134", "9223372036854775812", "1e2"],
                        ["000015", None, "-2.5E-3"],
                        ["AZ5", "NaN", "0.75"],
                        ["XT2", "9223372036854775813", "1.25"],
                    ])
                    import_chunks(source, db_path, "--column-transform", "Sheet1:serial:prefix:V-", chunk_size=size)
                    with closing(sqlite3.connect(db_path)) as conn:
                        rows = conn.execute("SELECT code, serial, amount FROM dest ORDER BY id").fetchall()
                    self.assertEqual(rows, [
                        ("000134", "V-9223372036854775812", 100.0),
                        ("000015", None, -0.0025),
                        ("AZ5", None, 0.75),
                        ("XT2", "V-9223372036854775813", 1.25),
                    ])

    def test_sqlite_text_append_preserves_mapped_codes_but_keeps_numeric_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.csv"
            db_path = Path(tmp) / "dest.db"
            source.write_text("code,qty\n000123,10\n,11\n000124,12\n", encoding="utf-8")
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE dest(number INTEGER, tag TEXT)")
            import_chunks(source, db_path, "--mode", "append", "--mapping", "Sheet1:qty=number,code=tag")
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT tag, number, typeof(number) FROM dest ORDER BY rowid").fetchall()
            self.assertEqual(rows, [("000123", 10, "integer"), (None, 11, "integer"), ("000124", 12, "integer")])

    def test_excel_numeric_cells_preserve_text_unique_constraints_across_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.xlsx"
            db_path = Path(tmp) / "dest.db"
            write_rows(source, [["tag", "code"], ["a", 9007199254740994], ["b", None], ["c", 9007199254740996]])
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executescript("CREATE TABLE dest(tag TEXT, code TEXT UNIQUE);"
                                   "INSERT INTO dest VALUES('seed', '9007199254740994');")
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                import_chunks(source, db_path, "--mode", "append", chunk_size=99)
            self.assertIn("UNIQUE constraint failed: dest.code", failure.exception.stdout)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM dest").fetchall(), [("seed", "9007199254740994")])

    def test_excel_merged_cells_match_plain_missing_values_before_transforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "merged.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "Sheet1"
            ws.append(["tag", "merged", "plain", "fault", "direct"])
            pairs = [("NaN", "#N/A"), ("0007", "live"), ("NAN", "none"), ("NA", "#DIV/0!")]
            for i, (text, value) in enumerate(pairs):
                start = 2 + i * 2
                for row in (start, start + 1):
                    ws.append([str(row), text, text, value, value])
                ws.merge_cells(f"B{start}:B{start+1}")
                ws.merge_cells(f"D{start}:D{start+1}")
            wb.save(source)
            wb.close()

            for size, transform in ((1, True), (4, True), (4, False)):
                with self.subTest(size=size, transform=transform):
                    db_path = Path(tmp) / f"dest-{size}-{transform}.db"
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.execute("CREATE TABLE dest(tag TEXT, merged TEXT, plain TEXT, fault TEXT, direct TEXT)")
                    columns = ("merged", "plain", "fault", "direct")
                    rules = ";".join(f"Sheet1:{name}:prefix:x-" for name in columns)
                    options = ["--column-transform", rules] if transform else []
                    import_chunks(source, db_path, "--mode", "append", *options, chunk_size=size)
                    with closing(sqlite3.connect(db_path)) as conn:
                        rows = conn.execute("SELECT merged, plain, fault, direct FROM dest ORDER BY rowid").fetchall()
                    prefix = "x-" if transform else ""
                    expected = [
                        (None, None, None, None),
                        (prefix + "0007", prefix + "0007", prefix + "live", prefix + "live"),
                        (prefix + "NAN", prefix + "NAN", prefix + "none", prefix + "none"),
                        (None, None, None, None),
                    ]
                    self.assertEqual(rows, [values for values in expected for _ in range(2)])

    def test_excel_numeric_cells_preserve_text_without_reformatting_literals(self):
        for size in (1, 99):
            with self.subTest(chunk_size=size), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.xlsx"
                db_path = Path(tmp) / "dest.db"
                write_rows(source, [
                    ["tag", "code", "literal", "amount", "day", "flag"],
                    ["a", 9007199254740994, "000120.0", 3.25, date(2026, 1, 5), True],
                    ["b", None, None, None, None, None],
                    ["c", 123, "000124", -2.5, date(2026, 1, 8), False],
                ])
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute("CREATE TABLE dest(tag TEXT, code TEXT, literal TEXT, amount TEXT, day TEXT, flag TEXT)")
                import_chunks(source, db_path, "--mode", "append", "--column-transform",
                              "Sheet1:day:date_format:%Y/%m/%d", chunk_size=size)
                with closing(sqlite3.connect(db_path)) as conn:
                    rows = conn.execute("SELECT * FROM dest ORDER BY rowid").fetchall()
                self.assertEqual(rows, [
                    ("a", "9007199254740994", "000120.0", "3.25", "2026/01/05", "1"),
                    ("b", None, None, None, None, None),
                    ("c", "123", "000124", "-2.5", "2026/01/08", "0"),
                ])

    def test_excel_numeric_cells_keep_dates_and_nulls_on_row_fallback(self):
        XDB = import_xdb()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.xlsx"
            headers = ["tag", "code", "day"]
            write_rows(source, [headers, ["a", 2**63, date(2026, 1, 5)], ["b", None, None]])
            args = (0, str(source), "Sheet1", 1, 99, headers, [], "excel", None,
                    {"tag": "prefix:T-", "day": "date_format:%Y/%m/%d"}, {i: "TEXT" for i in range(3)})
            with patch.object(XDB.pd.DataFrame, "select_dtypes", side_effect=RuntimeError("fallback")):
                _, rows, error = XDB.process_chunk(args)
            self.assertIsNone(error)
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.execute("CREATE TABLE dest(tag TEXT, code TEXT, day TEXT)")
                conn.executemany("INSERT INTO dest VALUES(?, ?, ?)", rows)
                self.assertEqual(conn.execute("SELECT * FROM dest ORDER BY rowid").fetchall(), [
                    ("T-a", "9223372036854775808", "2026/01/05"), ("T-b", None, None),
                ])

    def test_missing_values_do_not_distort_types_or_become_transformed_text(self):
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                db_path = Path(tmp) / "dest.db"
                write_rows(source, [
                    ["seq", "label", "missing", "amount"],
                    [1, None, None, "1e2"],
                    [2, "NaN", None, "-2.5E-2"],
                    [3, "hello", None, "2.5e1"],
                    [4, None, None, "4E-3"],
                    [5, None, None, "6e3"],
                ])
                import_chunks(source, db_path, "--column-transform", "Sheet1:label:prefix:x-")
                with closing(sqlite3.connect(db_path)) as conn:
                    types = {col[1]: col[2] for col in conn.execute("PRAGMA table_info(dest)")}
                    rows = conn.execute("SELECT seq, label, missing, amount FROM dest ORDER BY id").fetchall()

                self.assertEqual(rows, [
                    (1, None, None, 100.0),
                    (2, None, None, -0.025),
                    (3, "x-hello", None, 25.0),
                    (4, None, None, 0.004),
                    (5, None, None, 6000.0),
                ])
                self.assertEqual(types["label"], "TEXT")
                self.assertEqual(types["missing"], "TEXT")
                self.assertEqual(types["amount"], "REAL")

    def test_sqlite_memory_probe_preserves_mmap_limits_and_fallback(self):
        XDB = import_xdb()
        cases = [
            (None, 256 << 20),
            (OSError("memory stats unavailable"), 256 << 20),
            (0, 256 << 20),
            (256 << 20, 64 << 20),
            (1 << 30, 107374182),
            (4 << 30, 256 << 20),
        ]
        for available, expected in cases:
            with self.subTest(available=available), tempfile.TemporaryDirectory() as tmp:
                db = XDB.SQLiteDatabase(str(Path(tmp) / "probe.db"))
                with patch.object(XDB.psutil, "virtual_memory") as probe:
                    if isinstance(available, Exception):
                        probe.side_effect = available
                    else:
                        probe.return_value.available = available
                    try:
                        conn = db.connect()
                        self.assertEqual(conn.execute("PRAGMA mmap_size").fetchone(), (expected,))
                        self.assertEqual(conn.execute("SELECT 1").fetchone(), (1,))
                    finally:
                        db.disconnect()

    def test_sqlite_mapping_preserves_all_rows_across_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_path = tmp_path / "sample.csv"
            db_path = tmp_path / "mapped.db"
            csv_path.write_text("A,B\n1,x\n2,y\n3,z\n", encoding="utf-8")

            run_xdb(
                str(csv_path),
                "--db-type",
                "sqlite",
                "--sqlite-path",
                str(db_path),
                "--target-table",
                "mapped",
                "--mode",
                "overwrite",
                "--workers",
                "1",
                "--chunk-size",
                "2",
                "--mapping",
                "Sheet1:A=aa,B=bb",
                "--quiet",
            )

            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT aa, bb FROM mapped ORDER BY aa").fetchall()

            self.assertEqual(rows, [(1, "x"), (2, "y"), (3, "z")])

    def test_mapping_order_does_not_swap_column_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_path = tmp_path / "sample.csv"
            db_path = tmp_path / "mapped.db"
            csv_path.write_text("A,B\n1,x\n2,y\n3,z\n", encoding="utf-8")

            run_xdb(
                str(csv_path),
                "--db-type",
                "sqlite",
                "--sqlite-path",
                str(db_path),
                "--target-table",
                "mapped",
                "--mode",
                "overwrite",
                "--workers",
                "1",
                "--chunk-size",
                "10",
                "--mapping",
                "Sheet1:B=bb,A=aa",
                "--quiet",
            )

            with closing(sqlite3.connect(db_path)) as conn:
                table_info = conn.execute("PRAGMA table_info(mapped)").fetchall()
                rows = conn.execute("SELECT aa, bb FROM mapped ORDER BY aa").fetchall()

            types_by_name = {row[1]: row[2] for row in table_info}
            self.assertEqual(types_by_name["aa"], "INTEGER")
            self.assertEqual(types_by_name["bb"], "TEXT")
            self.assertEqual(rows, [(1, "x"), (2, "y"), (3, "z")])

    def test_identifier_sanitizer_keeps_common_audit_columns(self):
        XDB = import_xdb()

        self.assertEqual(XDB.sanitize_column_name("created_at"), "created_at")
        self.assertEqual(XDB.sanitize_column_name("updated_at"), "updated_at")
        self.assertEqual(XDB.sanitize_column_name("delete_flag"), "delete_flag")
        self.assertEqual(XDB.sanitize_column_name("select_code"), "select_code")

    def test_generated_pk_avoids_case_insensitive_id_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            xlsx_path = tmp_path / "sample.xlsx"
            db_path = tmp_path / "sample.db"

            wb = Workbook()
            ws = wb.active
            ws.title = "Data"
            ws.append(["ID", "Name"])
            ws.append([1, "Alice"])
            wb.save(xlsx_path)
            wb.close()

            run_xdb(
                str(xlsx_path),
                "--db-type",
                "sqlite",
                "--sqlite-path",
                str(db_path),
                "--target-table",
                "sample",
                "--mode",
                "overwrite",
                "--quiet",
            )

            with closing(sqlite3.connect(db_path)) as conn:
                table_info = conn.execute("PRAGMA table_info(sample)").fetchall()
                rows = conn.execute("SELECT xdb_id, ID, Name FROM sample").fetchall()

            columns = [row[1] for row in table_info]
            self.assertEqual(columns[:3], ["xdb_id", "ID", "Name"])
            self.assertEqual(rows, [(1, 1, "Alice")])

    def capture_mysql_import(self, source, chunk_size):
        XDB = import_xdb()
        with patch.object(XDB, "pymysql") as driver, patch.object(XDB, "tqdm"):
            conn = driver.connect.return_value
            cursor = conn.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = {"count": 0}
            cursor.fetchall.return_value = []
            result = XDB.file_to_database(
                str(source), "mysql", {}, target_table="dest", max_indices=0,
                max_workers=1, chunk_size=chunk_size,
            )

        self.assertTrue(result["success"], result)
        conn.rollback.assert_not_called()
        ddl, = [args[0] for args, _ in cursor.execute.call_args_list if "CREATE TABLE" in args[0]]
        cursor.executemany.assert_called_once()
        return ddl, cursor.executemany.call_args[0][1]

    def test_mysql_preserves_inference_for_sparse_and_empty_columns(self):
        for suffix in ("csv", "xlsx"):
            for values, expected in ((["000134", "AZ5", None], "VARCHAR(100)"), ([None] * 3, "DOUBLE")):
                with self.subTest(suffix=suffix, expected=expected), tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / f"source.{suffix}"
                    rows = list(enumerate(values, start=1))
                    write_rows(source, [["qty", "token"], *rows])
                    ddl, params = self.capture_mysql_import(source, chunk_size=99)
                    self.assertIn("`qty` INT", ddl)
                    self.assertIn(f"`token` {expected}", ddl)
                    self.assertEqual(params, rows)
                    qty_type = "float64" if expected == "DOUBLE" else "int"
                    self.assertEqual([type(qty).__name__ for qty, _ in params], [qty_type] * len(rows))

    def test_mysql_keeps_numeric_parameter_types_with_adjacent_decimals(self):
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                write_rows(source, [["qty", "amount"], [13, 1.25], [15, 2.5]])
                ddl, params = self.capture_mysql_import(source, chunk_size=99)
                self.assertIn("`qty` INT", ddl)
                self.assertIn("`amount` DOUBLE", ddl)
                self.assertEqual(params, [(13.0, 1.25), (15.0, 2.5)])
                # 数值相等时也要检查传给驱动的类型，PyMySQL 按具体类型选择编码器。
                types = [tuple(type(value).__name__ for value in row) for row in params]
                self.assertEqual(types, [("float64", "float64")] * 2)

    def test_mysql_keeps_double_for_large_integers_with_gaps(self):
        for suffix in ("csv", "xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / f"source.{suffix}"
                write_rows(source, [
                    ["qty", "token"], [1, "9007199254740993"], [2, None],
                    [3, "-9007199254740995"], [4, None],
                ])
                ddl, params = self.capture_mysql_import(source, chunk_size=2)
                self.assertIn("`qty` INT", ddl)
                self.assertIn("`token` DOUBLE", ddl)
                self.assertEqual(params, [
                    (1, float("9007199254740993")), (2, None),
                    (3, float("-9007199254740995")), (4, None),
                ])

    def test_mysql_mapping_write_uses_source_column_order(self):
        XDB = import_xdb()

        class FakeCursor:
            def __init__(self):
                self.executemany_calls = []

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def executemany(self, sql, rows):
                self.executemany_calls.append((sql, list(rows)))

            def execute(self, *args, **kwargs):
                return None

        class FakeConnection:
            def __init__(self):
                self.cursor_obj = FakeCursor()
                self.commits = 0

            def cursor(self):
                return self.cursor_obj

            def commit(self):
                self.commits += 1

            def rollback(self):
                pass

            def close(self):
                pass

        fake_conn = FakeConnection()
        db = XDB.MySQLDatabase("localhost", 3306, "root", "pass", "testdb")
        db.conn = fake_conn

        inserted = db.write_data(
            "mapped",
            ["A", "B"],
            [[(1, "x"), (2, "y"), (3, "z")]],
            {"B": "bb", "A": "aa"},
        )

        self.assertEqual(inserted, 3)
        self.assertEqual(fake_conn.commits, 1)
        sql, rows = fake_conn.cursor_obj.executemany_calls[0]
        self.assertIn("`aa`, `bb`", " ".join(sql.split()))
        self.assertEqual(rows, [(1, "x"), (2, "y"), (3, "z")])


if __name__ == "__main__":
    unittest.main()
