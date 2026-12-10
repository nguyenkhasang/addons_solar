"""Tier boundaries, VAT and monthly avoided-cost regression tests."""
from unittest import TestCase
from types import SimpleNamespace
from ..models.electricity_tariff import DEFAULT_RATES, current_electricity_rate, electricity_bill, validate_tariff
from ..models.smartsolar_dashboard import SmartSolarDashboard


class TestElectricityTariff(TestCase):
    def tariff(self, **changes):
        return dict(mode='tiered', flat_price=3000, vat_pct=8, rates=DEFAULT_RATES, **changes)

    def test_every_tier_boundary_and_fractional_kwh(self):
        tariff = self.tariff()
        for kwh, expected in [(0, 0), (100, 190100), (101, 192389),
                              (200, 419000), (201, 421894), (400, 997800),
                              (401, 1001256), (700, 2034600), (701, 2038444),
                              (800, 2419000), (100.5, 191245)]:
            with self.subTest(kwh=kwh):
                self.assertEqual(electricity_bill(kwh, tariff)['subtotal'], expected)
        self.assertEqual(electricity_bill(100, tariff),
                         dict(subtotal=190100, tax=15208, total=205308))

    def test_custom_rates_flat_price_and_zero_vat(self):
        tariff = self.tariff()
        tariff.update(rates=[1, 2, 3, 4, 5], vat_pct=0)
        self.assertEqual(electricity_bill(450, tariff)['total'], 1100)
        tariff.update(mode='flat', flat_price=2000, vat_pct=10)
        self.assertEqual(electricity_bill(12.5, tariff)['total'], 27500)
        self.assertIsNone(electricity_bill(None, tariff))

    def test_half_dong_rounds_up(self):
        tariff = self.tariff()
        tariff.update(mode='flat', flat_price=1, vat_pct=0)
        self.assertEqual(electricity_bill(0.5, tariff)['total'], 1)

    def test_invalid_configuration_is_rejected(self):
        for patch in [dict(vat_pct=-1), dict(vat_pct=101), dict(vat_pct=float('nan')),
                      dict(rates=[1]*4), dict(rates=[1]*7), dict(rates=[-1]*5), dict(flat_price=-1),
                      dict(mode='unknown')]:
            tariff = self.tariff()
            tariff.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_tariff(tariff)

    def test_closed_six_tier_snapshots_keep_original_boundaries(self):
        tariff = self.tariff()
        tariff['rates'] = [1984, 2050, 2380, 2998, 3350, 3460]
        for kwh, subtotal in [(50, 99200), (100, 201700), (200, 439700),
                              (300, 739500), (400, 1074500), (401, 1077960)]:
            with self.subTest(kwh=kwh):
                self.assertEqual(electricity_bill(kwh, tariff)['subtotal'], subtotal)

    def daily(self, inverter, grid):
        return dict(labels=['2026-10-01', '2026-10-02'],
                    inverter_kwh=inverter, grid_kwh=grid,
                    total_kwh=[a+b if a is not None and b is not None else None
                               for a, b in zip(inverter, grid)],
                    estimated=[False, False], notes=[None, None], coverage_pct=[100, 100])

    def test_savings_is_avoided_top_tiers_not_bill_for_solar_alone(self):
        daily = self.daily([50, 50], [150, 150])
        result = SmartSolarDashboard._build_energy_widgets(daily, [80, 80], 3000, tariff=self.tariff())
        self.assertEqual(result['payable'], 765072)
        self.assertEqual(result['without_solar'], 1077624)
        self.assertEqual(result['saved'], 312552)
        self.assertNotEqual(result['saved'], electricity_bill(100, self.tariff())['total'])

    def test_missing_branch_does_not_invent_savings(self):
        daily = self.daily([100, None], [50, 200])
        result = SmartSolarDashboard._build_energy_widgets(daily, [1, 2], 3000, tariff=self.tariff())
        self.assertEqual(result['billing_days'], 1)
        self.assertEqual(result['payable'], electricity_bill(50, self.tariff())['total'])
        self.assertEqual(result['saved'], electricity_bill(150, self.tariff())['total'] - result['payable'])
        daily = self.daily([None, None], [None, None])
        result = SmartSolarDashboard._build_energy_widgets(daily, [None, None], 3000, tariff=self.tariff())
        self.assertIsNone(result['saved'])
        self.assertIsNone(result['payable'])

    def test_month_tariff_is_not_reset_each_day(self):
        result = SmartSolarDashboard._build_energy_widgets(self.daily([0, 0], [50, 50]),
                                                          [0, 0], 3000, tariff=self.tariff())
        self.assertEqual(result['payable'], 205308)
        self.assertEqual(result['saved'], 0)

    def test_today_uses_monthly_total_load_tier_including_vat(self):
        tariff = self.tariff()
        daily = self.daily([93, 5], [300, 10])
        result = SmartSolarDashboard._build_energy_widgets(
            daily, [0, 0], 3000, daily['labels'][-1], tariff)
        self.assertEqual(result['today_payable'], 37325)  # 10 kWh at tier four plus VAT
        self.assertEqual(result['today_saved'], 18662)  # 5 kWh at the same rate plus VAT
        monthly_grid_bill = electricity_bill(310, tariff)['total']
        self.assertEqual(result['payable'], monthly_grid_bill)
        self.assertEqual(result['saved'], electricity_bill(408, tariff)['total'] - monthly_grid_bill)

    def test_current_rate_at_and_above_each_boundary(self):
        tariff = self.tariff()
        for limit, before, after in zip((100, 200, 400, 700), DEFAULT_RATES, DEFAULT_RATES[1:]):
            self.assertEqual(current_electricity_rate(limit, tariff), before)
            self.assertEqual(current_electricity_rate(limit + 0.001, tariff), after)
        tariff.update(mode='flat', flat_price=1700)
        self.assertEqual(current_electricity_rate(408, tariff), 1700)

    def test_today_missing_midnight_and_valid_zero(self):
        daily = self.daily([1, None], [1, 0])
        def bill(today):
            return SmartSolarDashboard._build_energy_widgets(daily, [0, 0], 3000, today)

        today = daily['labels'][-1]
        self.assertIsNone(bill(today)['today_saved'])
        self.assertIsNone(bill(today)['today_payable'])
        daily['inverter_kwh'][-1] = 0
        self.assertEqual(bill(today)['today_saved'], 0)
        self.assertEqual(bill(today)['today_payable'], 0)
        self.assertIsNone(bill('2026-10-03')['today_payable'])
        self.assertIsNone(bill('2026-10-03')['today_saved'])

    def test_separate_meters_do_not_share_tier_allowances(self):
        daily = self.daily([0, 0], [50, 50])
        bill = SmartSolarDashboard._build_energy_widgets(
            daily, [0, 0], 3000, daily['labels'][-1], self.tariff())
        combined = SmartSolarDashboard._sum_meter_bills([bill, bill])
        self.assertEqual(combined['payable'], 410616)
        self.assertNotEqual(combined['payable'], electricity_bill(200, self.tariff())['total'])
        self.assertEqual(combined['meter_count'], 2)
        self.assertEqual(combined['today_payable'], 205308)
        self.assertEqual(combined['today_saved'], 0)
        unknown = dict(bill, payable=None, today_payable=None)
        self.assertIsNone(SmartSolarDashboard._sum_meter_bills([bill, unknown])['payable'])
        self.assertIsNone(SmartSolarDashboard._sum_meter_bills([bill, unknown])['today_payable'])

    def test_settings_load_defaults_and_preserve_explicit_zero_rates_and_vat(self):
        # Legacy persisted settings must not become prices for the new bands.
        stored = {'smartsolar.tier_1_price': '1984', 'smartsolar.tier_2_price': '2050'}
        param = SimpleNamespace(get_param=lambda key, default: stored.get(key, default))
        param.sudo = lambda: param
        fake = SimpleNamespace(env={'ir.config_parameter': param})
        settings = SmartSolarDashboard._get_settings(fake)
        self.assertEqual(settings['tariff']['rates'], list(DEFAULT_RATES))
        self.assertEqual(settings['tariff']['vat_pct'], 8)
        self.assertEqual(settings['tariff']['mode'], 'tiered')
        stored.update({'smartsolar.five_tier_1_price': '0', 'smartsolar.electricity_vat': '0',
                       'smartsolar.tariff_mode': 'flat', 'smartsolar.billing_scope': 'shared'})
        settings = SmartSolarDashboard._get_settings(fake)
        self.assertEqual(settings['tariff']['rates'][0], 0)
        self.assertEqual(settings['tariff']['vat_pct'], 0)
        self.assertEqual(settings['tariff']['mode'], 'flat')
        self.assertEqual(settings['billing_scope'], 'shared')
