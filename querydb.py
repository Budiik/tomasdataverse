import sqlite3
for r in sqlite3.connect("./dv_sync.db").execute("select * from dv_links"):
    print(r)