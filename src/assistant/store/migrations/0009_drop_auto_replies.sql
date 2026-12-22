-- auto_replies only knew the latest reply to an address. Since 0006 the limit is counted from
-- auto_reply_log, which took its rows over, and nothing reads or writes this table.

DROP TABLE IF EXISTS auto_replies;
