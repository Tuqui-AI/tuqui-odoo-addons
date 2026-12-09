-- disconnect from Tuqui: the next activation mints a new client, so the copy never shares production's client_id
DELETE FROM tuqui_activation_nonce;
DELETE FROM tuqui_oauth_client;
-- invalidate the access tokens issued to production (the table exists only after the module update)
DO $$
BEGIN
    IF to_regclass('tuqui_oauth_access_token') IS NOT NULL THEN
        DELETE FROM tuqui_oauth_access_token;
    END IF;
END $$;
