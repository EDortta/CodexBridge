-- Control browser sessions are deliberately not OAuth credentials.
create table if not exists control_sessions (
  token_hash varchar(128) primary key,
  user_id varchar(255) not null,
  created_at timestamptz not null,
  last_seen_at timestamptz not null,
  expires_at timestamptz not null,
  revoked_at timestamptz null
);

create index if not exists control_sessions_user_id_idx on control_sessions (user_id);
create index if not exists control_sessions_expires_at_idx on control_sessions (expires_at);
