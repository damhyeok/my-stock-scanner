-- Synthetic dataset only; no production database or credential export.
CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO metadata VALUES ('data_kind','synthetic');
INSERT INTO metadata VALUES ('verification_code','SCANNER-PRIVATE-D1-V1');
INSERT INTO metadata VALUES ('snapshot_created_at_kst',strftime('%Y-%m-%dT%H:%M:%S','now','+9 hours')||'+09:00');
CREATE TABLE demo_quotes (date TEXT NOT NULL, ticker TEXT PRIMARY KEY, name TEXT NOT NULL, volume INTEGER);
INSERT INTO demo_quotes VALUES ('2026-12-02','900001','가상테스트 A',1200);
INSERT INTO demo_quotes VALUES ('2026-12-02','900002','가상테스트 B',0);
INSERT INTO demo_quotes VALUES ('2026-12-02','900003','가상테스트 C',NULL);
