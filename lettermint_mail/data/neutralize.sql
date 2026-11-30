-- A neutralized database is copied around. Remove the Lettermint credentials
-- and stop accepting webhook deliveries.
UPDATE ir_mail_server
   SET lettermint_token = NULL
 WHERE smtp_authentication = 'lettermint';
UPDATE lettermint_connection
   SET active = false,
       team_token = NULL,
       webhook_secret = NULL;
DELETE FROM lettermint_setup;
DELETE FROM lettermint_disconnect;
