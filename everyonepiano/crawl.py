"""
This script crawls everyonepiano.cn to read the title and author of music sheets with IDs in the given range, and writes
result to a text file.

Usage:
python crawl.py <from_id> <to_id>
"""

import sys
import requests
from bs4 import BeautifulSoup

URL_PATTERN = 'https://www.everyonepiano.cn/Piano-{id}.html'
RETRY = 10

def crawl(start, end):
	lines = []

	for i in range(start, end + 1):
		url = URL_PATTERN.format(id = i)

		for j in range(RETRY):
			try:
				response = requests.get(url)
				response.raise_for_status()  # Raise an exception for bad responses (4xx and 5xx)
				soup = BeautifulSoup(response.text, 'html.parser')

				title = get_title(soup)
				author = get_author(soup)
				fav = get_fav(soup)

				line = f'{url}\t{title}\t{author}\t{fav}'
				lines.append(line)
				print(line)

				break

			except requests.RequestException as e:
				print(f'Error fetching {url}: {e}')

	file_name = f'{start}-{end}.txt'
	with open(file_name, 'w', encoding='utf-8') as file:
		file.write('\n'.join(lines))

def get_title(soup):
	piano_head = soup.find('div', id='PianoHead')
	title_h1 = piano_head.find('h1')

	title = title_h1.text.strip().replace('-', ' - ')
	return title

def get_author(soup):
	pic_info = soup.find('div', class_='EOPReadPicInfo')
	author_li = pic_info.find('li')
	author_links = author_li.find_all('a')

	author = ' - '.join(link.text.strip() for link in author_links)
	return author

def get_fav(soup):
	pic_info = soup.find('div', class_='EOPReadPicInfo')
	fav_li = pic_info.find_all('li')[1]
	fav_text = fav_li.text.split('：')[-1]

	fav = int(fav_text) if fav_text.strip() else 0
	return fav

if __name__ == "__main__":
	start = int(sys.argv[1])
	end = int(sys.argv[2])
	crawl(start, end)
