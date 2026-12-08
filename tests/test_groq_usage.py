"""Synthetic wall clock, no requests or credentials."""
import unittest
from backend.livecue.application.groq_usage import AudioLimits,GroqUsage,UsageLimitReached,duration,retry_seconds
from backend.livecue.application.groq_usage import TokenLimits

MODEL='whisper-large-v3'


class GroqUsageTests(unittest.TestCase):
    def make(self,limits=AudioLimits(),offset=0):
        self.now=[86410.];return GroqUsage({MODEL:limits},clock=lambda:self.now[0],day_offset_seconds=offset)

    def test_minimum_ten_seconds_and_failed_attempts_are_not_refunded(self):
        usage=self.make();self.assertEqual(usage.reserve(MODEL,1.49),10)
        self.assertEqual(usage.reserve(MODEL,12),12)
        self.assertEqual((usage.snapshot(MODEL)['requests_day'],usage.snapshot(MODEL)['audio_seconds_day']),(2,22))

    def test_rpd_exact_limit_blocks_without_increment(self):
        usage=self.make(AudioLimits(rpd=2));usage.reserve(MODEL,1);usage.reserve(MODEL,1)
        with self.assertRaises(UsageLimitReached) as error:usage.reserve(MODEL,1)
        self.assertEqual(error.exception.code,'rpd');self.assertEqual(usage.snapshot(MODEL)['requests_day'],2)
        self.assertIn('오늘 무료 한도 소진',usage.notice(error.exception))

    def test_rolling_minute_does_not_reset_at_calendar_minute(self):
        usage=self.make(AudioLimits(rpm=1));self.now[0]=86459.;usage.reserve(MODEL,1)
        self.now[0]=86460.
        with self.assertRaises(UsageLimitReached):usage.reserve(MODEL,1)
        self.now[0]=86519.;usage.reserve(MODEL,1)

    def test_hour_and_day_audio_limits(self):
        for limits,code in ((AudioLimits(ash=10),'ash'),(AudioLimits(asd=10),'asd')):
            usage=self.make(limits);usage.reserve(MODEL,1)
            with self.assertRaises(UsageLimitReached) as error:usage.reserve(MODEL,1)
            self.assertEqual(error.exception.code,code)
            self.now[0]+=86400;usage.reserve(MODEL,1)

    def test_rolling_hour_audio_window_releases_only_after_3600_seconds(self):
        usage=self.make(AudioLimits(ash=10));start=self.now[0];usage.reserve(MODEL,1)
        for elapsed in (61.,3599.):
            self.now[0]=start+elapsed
            with self.assertRaises(UsageLimitReached) as error:usage.reserve(MODEL,1)
            self.assertEqual((error.exception.code,error.exception.reset_at),('ash',start+3600))
        self.now[0]=start+3600;usage.reserve(MODEL,1)

    def test_utc_day_boundary_keeps_rolling_hour_and_minute(self):
        usage=self.make(AudioLimits(rpd=1,rpm=1));self.now[0]=172799.;usage.reserve(MODEL,1)
        self.now[0]=172800.;self.assertEqual(usage.snapshot(MODEL)['requests_day'],0)
        with self.assertRaises(UsageLimitReached) as error:usage.reserve(MODEL,1)
        self.assertEqual(error.exception.code,'rpm')
        self.now[0]+=60;usage.reserve(MODEL,1)

    def test_configurable_day_boundary(self):
        usage=self.make(AudioLimits(rpd=1),offset=3600);self.now[0]=89999.;usage.reserve(MODEL,1)
        self.now[0]=90000.;self.assertEqual(usage.snapshot(MODEL)['requests_day'],0)

    def test_models_have_separate_budgets(self):
        usage=GroqUsage({'a':AudioLimits(rpd=1),'b':AudioLimits(rpd=1)})
        usage.reserve('a',1);usage.reserve('b',1)
        with self.assertRaises(UsageLimitReached):usage.reserve('a',1)

    def test_remote_remaining_is_stricter_and_cannot_increase_before_reset(self):
        usage=self.make();usage.reserve(MODEL,1)
        usage.observe(MODEL,{'X-RateLimit-Remaining-Requests':'1','X-RateLimit-Reset-Requests':'3s'},200)
        usage.observe(MODEL,{'x-ratelimit-remaining-requests':'999','x-ratelimit-reset-requests':'1s'},200)
        usage.reserve(MODEL,1)
        with self.assertRaises(UsageLimitReached):usage.reserve(MODEL,1)
        self.now[0]+=3;usage.reserve(MODEL,1)

    def test_remote_limit_without_remaining_and_audio_headers(self):
        for headers in ({'x-ratelimit-limit-requests':'1'},
                        {'x-ratelimit-remaining-audio-seconds':'9'}):
            usage=self.make();usage.reserve(MODEL,1);usage.observe(MODEL,headers,200)
            with self.assertRaises(UsageLimitReached):usage.reserve(MODEL,1)

    def test_retry_after_and_malformed_429_fail_closed(self):
        for value in ('4','invalid',None):
            usage=self.make();headers={} if value is None else {'Retry-After':value}
            usage.observe(MODEL,headers,429)
            with self.assertRaises(UsageLimitReached):usage.reserve(MODEL,1)

    def test_duration_parser_and_invalid_numbers(self):
        self.assertEqual(duration('1h2m3.5s'),3723.5);self.assertEqual(duration('100ms'),.1)
        self.assertEqual(retry_seconds('Thu, 01 Jan 1970 00:00:10 GMT',0),10)
        for value in ('nan','inf','-1','99999999','garbage'):self.assertIsNone(duration(value))
        usage=self.make()
        for value in (True,0,31,float('nan')):
            with self.assertRaises(ValueError):usage.reserve(MODEL,value)
        self.now[0]-=1
        usage.snapshot(MODEL);self.now[0]-=1
        with self.assertRaises(ValueError):usage.snapshot(MODEL)

    def test_local_limit_cannot_be_relaxed_by_headers_and_check_is_non_consuming(self):
        usage=self.make(AudioLimits(rpd=1));usage.check(MODEL);self.assertEqual(usage.snapshot(MODEL)['requests_day'],0)
        usage.reserve(MODEL,1);usage.observe(MODEL,{'x-ratelimit-remaining-requests':'99999'},200)
        with self.assertRaises(UsageLimitReached):usage.check(MODEL)


class GroqTokenUsageTests(unittest.TestCase):
    def make(self,limits=TokenLimits()):
        self.now=[86410.];return GroqUsage({'model':limits},clock=lambda:self.now[0])

    def test_reservation_is_reconciled_with_actual_usage(self):
        usage=self.make();ticket=usage.reserve_tokens('model',100,256)
        self.assertEqual(usage.snapshot('model')['tokens_day'],356)
        usage.settle_tokens(ticket,150)
        self.assertEqual((usage.snapshot('model')['tokens_day'],usage.snapshot('model')['tokens_minute']),(150,150))
        with self.assertRaises(ValueError):usage.settle_tokens(ticket,150)

    def test_unknown_usage_keeps_reservation_and_releases_pending_receipt(self):
        usage=self.make();ticket=usage.reserve_tokens('model',100,256);usage.finish_tokens(ticket)
        self.assertEqual(usage.snapshot('model')['tokens_day'],356)
        with self.assertRaises(ValueError):usage.settle_tokens(ticket,1)

    def test_tpm_preflight_does_not_consume_request(self):
        usage=self.make(TokenLimits(tpm=100))
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',101,0)
        self.assertEqual(usage.snapshot('model')['requests_day'],0)

    def test_large_actual_reasoning_usage_blocks_next_reservation(self):
        usage=self.make(TokenLimits(tpm=8000));ticket=usage.reserve_tokens('model',100,256)
        usage.settle_tokens(ticket,7900)
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',101,0)

    def test_rolling_minute_and_day_token_limits(self):
        usage=self.make(TokenLimits(tpm=100,tpd=200));a=usage.reserve_tokens('model',100,0);usage.finish_tokens(a)
        self.now[0]+=59.99
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',1,0)
        self.now[0]+=.01;b=usage.reserve_tokens('model',100,0);usage.finish_tokens(b)
        self.now[0]+=60
        with self.assertRaises(UsageLimitReached) as error:usage.reserve_tokens('model',1,0)
        self.assertEqual(error.exception.code,'tpd');self.now[0]=172800.;usage.reserve_tokens('model',1,0)

    def test_settlement_after_utc_boundary_and_minute_expiry_is_conservative(self):
        usage=self.make();self.now[0]=172799.;ticket=usage.reserve_tokens('model',100,0)
        self.now[0]=172860.;usage.settle_tokens(ticket,50)
        self.assertEqual((usage.snapshot('model')['tokens_day'],usage.snapshot('model')['tokens_minute']),(50,50))

    def test_models_and_audio_budgets_remain_independent(self):
        usage=GroqUsage({'model':TokenLimits(tpd=100),'other':TokenLimits(tpd=100),'audio':AudioLimits()})
        usage.reserve_tokens('model',100,0);usage.reserve_tokens('other',100,0);usage.reserve('audio',1)
        self.assertEqual(usage.snapshot('audio')['audio_seconds_day'],10)
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',1,0)
        with self.assertRaises(ValueError):usage.reserve('model',1)
        with self.assertRaises(ValueError):usage.reserve_tokens('audio',1,0)

    def test_server_token_headers_are_stricter(self):
        usage=self.make();ticket=usage.reserve_tokens('model',100,0);usage.settle_tokens(ticket,50)
        usage.observe('model',{'x-ratelimit-remaining-tokens':'10','x-ratelimit-reset-tokens':'5s'},200)
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',11,0)
        self.now[0]+=5;usage.reserve_tokens('model',11,0)

    def test_server_tpm_header_uses_rolling_minute_not_day_total(self):
        for remaining in (None,'100'):
            with self.subTest(remaining=remaining):
                usage=self.make(TokenLimits(tpm=100,tpd=1000))
                ticket=usage.reserve_tokens('model',100,0);usage.settle_tokens(ticket,100)
                self.now[0]+=60
                headers={'x-ratelimit-limit-tokens':'100','x-ratelimit-reset-tokens':'60s'}
                if remaining is not None:headers['x-ratelimit-remaining-tokens']=remaining
                usage.observe('model',headers,200)
                ticket=usage.reserve_tokens('model',100,0);usage.settle_tokens(ticket,100)
                self.assertEqual((usage.snapshot('model')['tokens_day'],usage.snapshot('model')['tokens_minute']),(200,100))
                with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',1,0)

    def test_rpm_rpd_and_estimate_types(self):
        usage=self.make(TokenLimits(rpm=1,rpd=2));usage.reserve_tokens('model',1,0)
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',1,0)
        self.now[0]+=60;usage.reserve_tokens('model',1,0);self.now[0]+=60
        with self.assertRaises(UsageLimitReached):usage.reserve_tokens('model',1,0)
        for value in (True,-1,float('nan')):
            with self.assertRaises(ValueError):usage.reserve_tokens('model',value,1)


if __name__=='__main__':unittest.main()
