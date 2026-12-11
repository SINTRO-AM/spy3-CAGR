# Reference data shipped with the code

| File | Content | Source |
|---|---|---|
| `tbill_dtb3.csv` | 3-month US Treasury bill rate, secondary market, % p.a. (discount basis), 11/1999–12/2002 | FRED series DTB3, Board of Governors of the Federal Reserve System (public domain) |

The T-bill file covers the risk-off leg before SHY was listed (07/2002). It is used only where
the Yahoo series `^IRX` is missing, for example when the price cache is rebuilt after a
server restart and Yahoo rejects the request. Without it the risk-off leg would earn 0%
before 07/2002 and every figure from 2000 would be understated.
