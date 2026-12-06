"""Filing-reviewed ANET conventional borrowing balances, excluding leases.

A missing XBRL tag is not zero. These are individually reviewed reporting
periods, not a standing assumption that ANET never incurs debt. The zero is
inferred from the consolidated balance sheet and relevant disclosures, not
necessarily an explicit zero-valued standard XBRL fact. Never carry forward.
This is borrower-capacity evidence, separate from the debt-financing ledger.
"""

REVIEWED_DEBT_DEFINITION = "Filing-reviewed borrowing debt excluding leases"
# period end, filed, accession, SEC source URL, form, review note
ANET_ZERO_DEBT_REVIEWS = (
    ('2014-09-30', '2014-11-07', '0001596532-14-000005', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653214000005/aristanetworksinc2014930-1.htm', '10-Q', 'Convertible notes extinguished at IPO; balance sheet reports zero on both note lines. Lease financing obligations excluded.'),
    ('2015-09-30', '2015-11-06', '0001596532-15-000176', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653215000176/aristanetworksinc2015930-1.htm', '10-Q', 'Balance sheet has no conventional debt line; lease financing obligations excluded.'),
    ('2016-09-30', '2016-11-03', '0001596532-16-000331', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653216000331/aristanetworksincq316-10q.htm', '10-Q', 'Balance sheet has no conventional debt line; lease financing obligations excluded.'),
    ('2017-09-30', '2017-11-03', '0001596532-17-000251', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653217000251/aristanetworksincq317-10q.htm', '10-Q', 'Balance sheet has no conventional debt line; lease financing obligations excluded.'),
    ('2018-09-30', '2018-11-05', '0001596532-18-000233', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653218000233/anet20180930-10q.htm', '10-Q', 'Balance sheet has no conventional debt line; lease financing obligations excluded.'),
    ('2019-09-30', '2019-11-01', '0001596532-19-000230', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653219000230/anet20190930-10q.htm', '10-Q', 'No conventional debt line; former headquarters financing lease derecognized on ASC 842 adoption; operating leases excluded.'),
    ('2020-09-30', '2020-11-03', '0001596532-20-000226', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653220000226/anet-20200930.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2021-09-30', '2021-11-02', '0001596532-21-000354', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653221000354/anet-20210930.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2022-09-30', '2022-11-01', '0001596532-22-000294', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653222000294/anet-20220930.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2023-09-30', '2023-10-31', '0001596532-23-000274', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653223000274/anet-20230930.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2024-09-30', '2024-11-08', '0001596532-24-000368', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653224000368/anet-20240930.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2024-12-31', '2025-02-19', '0001596532-25-000028', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653225000028/anet-20241231.htm', '10-K', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2025-03-31', '2025-05-07', '0001596532-25-000106', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653225000106/anet-20250331.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2025-06-30', '2025-08-06', '0001596532-25-000216', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653225000216/anet-20250630.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2025-09-30', '2025-11-05', '0001596532-25-000286', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653225000286/anet-20250930.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2025-12-31', '2026-02-17', '0001596532-26-000013', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653226000013/anet-20251231.htm', '10-K', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2026-03-31', '2026-05-06', '0001596532-26-000078', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653226000078/anet-20260331.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2026-06-30', '2026-08-05', '0001596532-26-000175', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653226000175/anet-20260630.htm', '10-Q', 'Consolidated balance sheet has no conventional borrowing line; leases excluded. Debt securities held as assets are not issuer debt.'),
    ('2026-09-30', '2026-11-04', '0001596532-26-000254', 'https://www.sec.gov/Archives/edgar/data/1596532/000159653226000254/R2.htm', '10-Q', 'SEC extracted consolidated balance sheet (R2); no conventional debt line; leases excluded. Filing index confirms filing date.'),
)
