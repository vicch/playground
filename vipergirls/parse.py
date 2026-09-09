# This script parses out album titles and picture URLs from downloaded vipergirls HTML page.

import sys

from bs4 import BeautifulSoup

def parse(html):
	soup = BeautifulSoup(html, 'html.parser')
	blocks = soup.find_all('blockquote', class_='postcontent')
	
	with open('result.txt', 'a') as file:
		for block in blocks:
			title, links = parse_block(block)
			file.write(title + '\n')
			file.write('\n'.join(links) + '\n\n')

def parse_block(block):
	title = block.contents[0]
	links = block.find_all('a')
	return title, [l['href']for l in links]

def get_html(filename):
	with open(filename, 'r') as file:
		return file.read().replace('\n', '')

if __name__ == '__main__':
	filename = str(sys.argv[1])
	parse(get_html(filename))
