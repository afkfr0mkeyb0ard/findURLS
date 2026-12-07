# findURLS
Python script to find URLs from a web page and spidering a website

```
$ python3 findUrls.py -h
usage: findUrls.py [-h] [-s] [-v] [-d DELAY] [-t TIMEOUT] [-x PROXY] [-k] [-A USER_AGENT] [--max-pages MAX_PAGES] url

Web URL, Endpoint and Parameter Discovery

positional arguments:
  url                   Target URL (authorized testing only)

options:
  -h, --help            show this help message and exit
  -s, --spider          Recursively crawl internal pages
  -v, --verbose         Display discovered URLs
  -d, --delay DELAY     Delay between requests (default: 0.3)
  -t, --timeout TIMEOUT
                        HTTP timeout (default: 15)
  -x, --proxy PROXY     HTTP proxy (Burp/ZAP)
  -k, --insecure        Disable TLS verification
  -A, --user-agent USER_AGENT
                        Custom User-Agent
  --max-pages MAX_PAGES
                        Maximum number of fetched resources
```

## Features

```
[+] Find URLs in all pages (HTML, JS, ...)
[+] Find potential API paths
[+] Find IP addresses
[+] Save all findings to files
```
