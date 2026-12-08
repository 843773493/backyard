CREATE TABLE user_questions (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id TEXT NOT NULL UNIQUE,
    markdown TEXT NOT NULL,
    turn_id TEXT,
    model_call_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX user_questions_visible ON user_questions(deleted_at,sequence);
CREATE TABLE user_question_state (singleton_id INTEGER PRIMARY KEY CHECK(singleton_id=1),revision INTEGER NOT NULL);
INSERT INTO user_question_state VALUES(1,0);
CREATE TRIGGER user_question_insert AFTER INSERT ON user_questions BEGIN
    UPDATE user_question_state SET revision=revision+1 WHERE singleton_id=1;
END;
CREATE TRIGGER user_question_update AFTER UPDATE ON user_questions BEGIN
    UPDATE user_question_state SET revision=revision+1 WHERE singleton_id=1;
END;
