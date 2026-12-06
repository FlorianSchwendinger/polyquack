def test_bind_names_for_each_style() -> None:
    from polyquack.translate import bind_names

    assert bind_names("SELECT * FROM t WHERE a = :id AND b = :1", "oracle") == ("id", "1")
    assert bind_names("SELECT * FROM t WHERE a = %s AND b = %s", "mysql") == ("1", "2")
    assert bind_names("SELECT * FROM t WHERE a = @id", "tsql") == ("id",)
    assert bind_names("SELECT 'a:b' FROM t", "postgres") == ()
