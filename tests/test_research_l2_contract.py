"""合成逻辑测试：仅验证 L2 数据合同/解析函数的确定性行为。

非真机证据：所用日期/标签/参数/评价文本均为合成样例，不代表手机淘宝真实 UI 节点结构，
不得据此宣称真机兼容或真实采集能力已验收。
"""
from __future__ import annotations

import sqlite3
import unittest

from research import l2_parsing
from research.store import Store

ANCHOR = '2026-12-29T10:30:00+08:00'


def seed_store():
    store = Store.connect(':memory:')
    cid = store.create_campaign('合成逻辑测试')
    shop_id = store.upsert_shop(0, '合成店铺', 'https://shop1.taobao.com/', '龙牙',
                                shop_id='1', seller_id='2')
    rid = store.create_run(cid, shop_id)
    pid = store.upsert_product(shop_id, item_id='100000000001',
                               identity_status='verified', brand_state='target',
                               seller_id='2', title_display='合成标题')
    ev = store.insert_evidence(kind='synthetic_fixture', source='unit_test',
                               campaign_id=cid, run_id=rid, shop_id=shop_id,
                               product_id=pid, payload={'synthetic': True},
                               collected_at=ANCHOR, note='合成逻辑测试夹具')
    return store, cid, shop_id, rid, pid, ev


class ReviewDateLogicTests(unittest.TestCase):
    def test_absolute_dates_keep_raw_and_normalize(self):
        for raw, want, precision in (
            ('2026-12-20', '2026-12-20', 'day'),
            ('2026年12月20日 购买后评价', '2026-12-20', 'day'),
            ('2026/01/05', '2026-01-05', 'day'),
            ('2026年12月', '2026-12', 'month'),
        ):
            d = l2_parsing.parse_review_date(raw, ANCHOR)
            self.assertEqual(d['date_state'], 'present', raw)
            self.assertEqual(d['date_value'], want, raw)
            self.assertEqual(d['date_precision'], precision, raw)
            self.assertEqual(d['date_raw'], raw)
            self.assertEqual(d['date_kind'], 'absolute')

    def test_invalid_calendar_date_is_unknown_without_fabricated_value(self):
        d = l2_parsing.parse_review_date('2026-02-30', ANCHOR)
        self.assertEqual(d['date_state'], 'unknown')
        self.assertIsNone(d['date_value'])
        self.assertEqual(d['date_raw'], '2026-02-30')

    def test_relative_dates_require_capture_anchor(self):
        d = l2_parsing.parse_review_date('3天前', ANCHOR)
        self.assertEqual(d['date_state'], 'present')
        self.assertEqual(d['date_value'], '2026-12-26')
        self.assertEqual(d['date_kind'], 'relative')
        self.assertEqual(d['anchor_at'], ANCHOR)
        self.assertEqual(l2_parsing.parse_review_date('昨天', ANCHOR)['date_value'], '2026-12-28')
        self.assertEqual(l2_parsing.parse_review_date('2小时前', ANCHOR)['date_value'], '2026-12-29')
        self.assertEqual(l2_parsing.parse_review_date('2026-12-29T00:10:00+08:00', '2026-01-01T00:00:00Z')['date_state'], 'present')
        missing = l2_parsing.parse_review_date('3天前', None)
        self.assertEqual(missing['date_state'], 'unknown')
        self.assertIsNone(missing['date_value'])
        self.assertEqual(missing['date_kind'], 'relative')
        self.assertEqual(missing['date_raw'], '3天前')
        self.assertIn('anchor', missing['note'])

    def test_month_or_year_relative_not_fabricated(self):
        d = l2_parsing.parse_review_date('2个月前', ANCHOR)
        self.assertEqual(d['date_state'], 'unknown')
        self.assertIsNone(d['date_value'])
        self.assertEqual(d['date_kind'], 'relative')

    def test_field_states_distinguish_unknown_none_collected_not_applicable(self):
        self.assertEqual(l2_parsing.parse_review_date('', ANCHOR)['date_state'], 'unknown')
        self.assertEqual(
            l2_parsing.parse_review_date('', ANCHOR, collected=False)['date_state'],
            'not_collected')
        self.assertEqual(
            l2_parsing.parse_review_date('2026-12-20', ANCHOR, applicable=False)['date_state'],
            'not_applicable')


class ReviewLabelsPrivacyLogicTests(unittest.TestCase):
    def test_labels_only_from_explicit_page_tokens_never_default_normal(self):
        none = l2_parsing.parse_review_labels([])
        self.assertEqual(none['review_kind'], 'unknown')
        self.assertEqual(none['review_kind_state'], 'unknown')
        self.assertNotEqual(none['review_kind'], 'normal')
        self.assertEqual(l2_parsing.parse_review_labels(['追评'])['review_kind'], 'follow_up')
        self.assertEqual(l2_parsing.parse_review_labels(['差评'])['review_kind'], 'negative')
        self.assertEqual(l2_parsing.parse_review_labels(['常规'])['review_kind'], 'normal')
        self.assertEqual(l2_parsing.parse_review_labels(['平台新标签'])['review_kind'], 'other')
        self.assertEqual(l2_parsing.parse_review_labels([], collected=False)['review_kind_state'],
                         'not_collected')

    def test_card_masks_identifiers_and_has_no_reviewer_identity_field(self):
        card = l2_parsing.normalize_review_card(
            text='联系 13800138000 或 a@b.com 看 https://x.example/y，订单 123456789',
            spec='黑色；L', date_raw='2026-12-20', label_texts=['差评'],
            captured_at=ANCHOR)
        for leak in ('13800138000', 'a@b.com', 'https://x.example', '123456789'):
            self.assertNotIn(leak, card['text_masked'])
        self.assertEqual(card['review_kind'], 'negative')
        self.assertEqual(card['review_date_value'], '2026-12-20')
        self.assertNotIn('nickname', card)
        self.assertNotIn('buyer', card)
        self.assertEqual(card['dedup_key'], l2_parsing.normalize_review_card(
            text=card['text_masked'], captured_at=ANCHOR)['dedup_key'])


class ProductParametersLogicTests(unittest.TestCase):
    def test_only_explicit_kv_lines_are_kept_not_title_or_promo(self):
        title = '龙牙隐炽G100鹅绒服 充绒量200g 蓬松度800'
        out = l2_parsing.parse_product_parameters([
            title, '优惠：满300减50', '面料：锦纶 100%', '充绒量：150g', '货号：LY-001',
            '优惠前', '品牌:龙牙', '面料：锦纶 100%',
        ], evidence_anchor=ANCHOR)
        self.assertEqual(out['state'], 'present')
        self.assertEqual([i['key_norm'] for i in out['items']],
                         ['fabric', 'down_fill_weight', 'article_no', 'brand'])
        self.assertEqual(out['items'][0]['key_raw'], '面料')
        self.assertEqual(out['items'][0]['value_raw'], '锦纶 100%')
        self.assertEqual(out['article_no'], 'LY-001')
        self.assertTrue(all(i['evidence_anchor'] == ANCHOR for i in out['items']))
        self.assertFalse(any('200g' in i['value_raw'] or '800' in i['value_raw']
                             for i in out['items']))

    def test_missing_or_uncollected_parameters_distinguish_unknown(self):
        obs = l2_parsing.parse_product_parameters(['品牌', '图片详情'], evidence_anchor=ANCHOR)
        self.assertEqual(obs['state'], 'unknown')
        self.assertEqual(obs['items'], [])
        self.assertEqual(obs['article_no_state'], 'unknown')
        nc = l2_parsing.parse_product_parameters([], collected=False)
        self.assertEqual(nc['state'], 'not_collected')
        self.assertEqual(nc['article_no_state'], 'not_collected')


class ReviewTrailingInteractionTests(unittest.TestCase):
    def test_strips_trailing_interaction_suffix_and_merges_dedup_key(self):
        with_suffix = l2_parsing.normalize_review_card(
            text='质量很好面料舒服凸17曰6', spec='黑色；L', captured_at=ANCHOR)
        clean = l2_parsing.normalize_review_card(
            text='质量很好面料舒服', spec='黑色；L', captured_at=ANCHOR)
        self.assertEqual(with_suffix['text_masked'], '质量很好面料舒服')
        self.assertEqual(with_suffix['dedup_key'], clean['dedup_key'])
        self.assertEqual(
            l2_parsing.strip_trailing_interaction_suffix('物流很快包装完好 凸１７曰６'),
            '物流很快包装完好')

    def test_legal_specs_and_numbers_are_not_stripped(self):
        for raw in ('身高175/96A 体重120g 含绒90%', '尺码175/96A', '充绒量120g', '含绒量90%'):
            self.assertEqual(l2_parsing.strip_trailing_interaction_suffix(raw), raw)
            card = l2_parsing.normalize_review_card(text=raw, captured_at=ANCHOR)
            self.assertEqual(card['text_masked'], raw)

    def test_single_group_ambiguity_is_kept(self):
        raw = '版型偏小凸17'
        self.assertEqual(l2_parsing.strip_trailing_interaction_suffix(raw), raw)
        self.assertEqual(
            l2_parsing.normalize_review_card(text=raw, captured_at=ANCHOR)['text_masked'], raw)

    def test_overlong_suffix_or_too_short_body_is_kept(self):
        too_long = '质量很好凸11曰22口33回44凸55凹66'
        self.assertEqual(l2_parsing.strip_trailing_interaction_suffix(too_long), too_long)
        short_body = '好凸17曰6'
        self.assertEqual(l2_parsing.strip_trailing_interaction_suffix(short_body), short_body)


class StoreL2ContractTests(unittest.TestCase):
    def test_review_dedup_per_product_requires_evidence_and_append_only(self):
        store, cid, shop_id, rid, pid, ev = seed_store()
        other_pid = store.upsert_product(shop_id, item_id='100000000002',
                                         identity_status='verified', brand_state='target',
                                         seller_id='2', title_display='另一合成商品')
        card = l2_parsing.normalize_review_card(
            text='合成评价正文 A', spec='黑色；L', date_raw='3天前', label_texts=['追评'],
            captured_at=ANCHOR)
        first = store.record_review_observation(
            product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
            observed_at=ANCHOR, evidence_id=ev, card=card)
        dup = store.record_review_observation(
            product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
            observed_at=ANCHOR, evidence_id=ev, card=card)
        self.assertTrue(first['inserted'])
        self.assertFalse(dup['inserted'])
        self.assertEqual(first['id'], dup['id'])
        other = store.record_review_observation(
            product_id=other_pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
            observed_at=ANCHOR, evidence_id=ev, card=card)
        self.assertTrue(other['inserted'])
        rows = store.get_review_observations(pid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['review_date_value'], '2026-12-26')
        self.assertEqual(rows[0]['review_kind'], 'follow_up')
        self.assertEqual(rows[0]['evidence_id'], ev)
        with self.assertRaises(sqlite3.DatabaseError):
            store.db.execute('UPDATE review_observations SET notes=? WHERE id=?', ('x', first['id']))
        with self.assertRaises(sqlite3.DatabaseError):
            store.db.execute('DELETE FROM review_observations WHERE id=?', (first['id'],))
        with self.assertRaises(ValueError):
            store.record_review_observation(
                product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
                observed_at=ANCHOR, evidence_id=999999, card=card)
        bad = dict(card, dedup_key='bad-key', review_date_value='2026-12-26',
                   review_date_kind='relative', capture_anchor_at='')
        with self.assertRaises(ValueError):
            store.record_review_observation(
                product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
                observed_at='', evidence_id=ev, card=bad)
        store.close()

    def test_parameters_insert_only_explicit_evidence_anchored_values(self):
        store, cid, shop_id, rid, pid, ev = seed_store()
        parsed = l2_parsing.parse_product_parameters(
            ['材质：棉', '充绒量：150g', '优惠：满300减50'], evidence_anchor=ANCHOR)
        res = store.record_product_parameters(
            product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
            observed_at=ANCHOR, evidence_id=ev, parsed=parsed)
        self.assertEqual(res['inserted'], 2)
        again = store.record_product_parameters(
            product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
            observed_at=ANCHOR, evidence_id=ev, parsed=parsed)
        self.assertEqual(again['inserted'], 0)
        rows = store.get_product_parameters(pid)
        self.assertEqual([(r['key_norm'], r['value_raw']) for r in rows],
                         [('material', '棉'), ('down_fill_weight', '150g')])
        self.assertTrue(all(r['evidence_id'] == ev for r in rows))
        with self.assertRaises(sqlite3.DatabaseError):
            store.db.execute('DELETE FROM product_parameters WHERE id=?', (rows[0]['id'],))
        with self.assertRaises(ValueError):
            store.record_product_parameters(
                product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
                observed_at=ANCHOR, evidence_id=ev,
                parsed={'items': [{'key_raw': '优惠', 'value_raw': '满300减50'}]})
        with self.assertRaises(ValueError):
            store.record_product_parameters(
                product_id=pid, campaign_id=cid, run_id=rid, shop_id=shop_id,
                observed_at=ANCHOR, evidence_id=999999, parsed=parsed)
        store.close()


if __name__ == '__main__':
    unittest.main()
