-- R37: a revert click stored Slack's response_url, a capability URL that posts into the
-- channel, in an event payload the public API returned verbatim. The click now records
-- only whether the request came through Slack.
UPDATE incident_events
   SET payload = (payload - 'response_url')
                 || jsonb_build_object('via_slack', payload ->> 'response_url' IS NOT NULL)
 WHERE event_type = 'revert_pr_requested' AND payload ? 'response_url';
