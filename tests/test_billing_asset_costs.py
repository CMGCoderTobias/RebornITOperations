import copy
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from aws_inventory import AWSConnection

class BillingAssetCostsTest(unittest.TestCase):
    def test_three_servers_and_migration_boundary(self):
        with tempfile.TemporaryDirectory() as folder:
            document={'assets':[dict(id=i,provider='AWS',details={'account':'123'},revision=1,cost=p,cost_notes='') for i,p in [('vpn',5),('windows',44),('worker',44)]]}
            store=SimpleNamespace(path=Path(folder)/'inventory.sqlite3',read=lambda:copy.deepcopy(document),replace=lambda doc:document.update(doc))
            connection=AWSConnection(SimpleNamespace(store=store,lock=threading.RLock()))
            connection.report={}
            connection.link_billing({'service':'Amazon Lightsail','asset_ids':['vpn','windows','worker'],'plan_prices':{'vpn':5,'windows':44,'worker':44},'effective_from':'2000-11-01'})
            def report(start,end,amount):return {'account':'123','billing_history':[{'TimePeriod':{'Start':start,'End':end},'Groups':[{'Keys':['Amazon Lightsail'],'Metrics':{'UnblendedCost':{'Amount':amount,'Unit':'USD'}}}]}]}
            connection.apply_billing_costs(report('2000-10-01','2000-11-01','41.35'))
            self.assertEqual([a['cost'] for a in document['assets']],[5,44,44])
            connection.apply_billing_costs(report('2000-11-01','2000-12-01','100.01'))
            self.assertEqual([a['cost'] for a in document['assets']],[7.33,46.34,46.34])
            connection.apply_billing_costs(report('2000-12-01','2001-01-01','1.00'))
            self.assertAlmostEqual(sum(a['cost'] for a in document['assets']),1.00)

    def test_complete_month_updates_assets_preserving_manual_data(self):
        with tempfile.TemporaryDirectory() as folder:
            assets=[dict(id=i,provider='AWS',details={'account':'123'},revision=2,cost_notes='Manual note',last_verified='2000-01-01') for i in ['linux','windows']]
            document={'assets':assets}
            store=SimpleNamespace(path=Path(folder)/'inventory.sqlite3',read=lambda:copy.deepcopy(document),replace=lambda doc:document.update(doc))
            connection=AWSConnection(SimpleNamespace(store=store,lock=threading.RLock()))
            connection.billing_links={'Amazon Lightsail':{'method':'plan_plus_shared_overage','asset_ids':['linux','windows'],'plan_prices':{'linux':5,'windows':22}}}
            def period(start,end,amount):return {'TimePeriod':{'Start':start,'End':end},'checked_date':'2000-10-01','Groups':[{'Keys':['Amazon Lightsail'],'Metrics':{'UnblendedCost':{'Amount':amount,'Unit':'USD'}}}]}
            report={'account':'123','billing_history':[period('2000-08-01','2000-09-01','41.4021674133'),period('2000-09-01','2000-09-27','99')]}
            connection.apply_billing_costs(report)
            self.assertEqual([a['cost'] for a in document['assets']],[12.2,29.2])
            self.assertEqual([a['expected_cost'] for a in document['assets']],[5,22])
            for a in document['assets']:
                self.assertTrue(a['cost_notes'].startswith('Manual note'))
                self.assertEqual(a['last_verified'],'2000-01-01')
                self.assertEqual(a['revision'],3)
            connection.apply_billing_costs(report)
            self.assertEqual([a['revision'] for a in document['assets']],[3,3])
