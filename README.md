# findURLS
Python script to find URLs from a web page and spidering a website

```
$ python3 findurls.py -h                          
usage: findurls.py [-h] [-s] [-D DEPTH] [--dynamic] [-v] [-d DELAY] [-t TIMEOUT] [-w THREADS]
                  [--max-pages MAX_PAGES] [-x PROXY] [-k] [-A USER_AGENT]
                  url

HTTP and Dynamic Web Crawler

positional arguments:
  url                   Target URL

options:
  -h, --help            show this help message and exit
  -s, --spider          Recursive crawl (unlimited depth)
  -D, --depth DEPTH     Maximum depth: 0 = target only, 1 = target + what it references (default without -s), N =
                        N levels
  --dynamic             Enable Playwright browser mode (forces 1 thread)
  -v, --verbose
  -d, --delay DELAY     Delay in seconds after each resource, per thread
  -t, --timeout TIMEOUT
  -w, --threads THREADS
                        Concurrent workers (ignored with --dynamic)
  --max-pages MAX_PAGES
  -x, --proxy PROXY
  -k, --insecure
  -A, --user-agent USER_AGENT
```

## Features

```
[+] Find URLs in all pages (HTML, JS, ...)
[+] Find potential API paths
[+] Find IP addresses
[+] Save all findings to files
```
