export function majorColour(item) {
	const keys = item?.item_keys?.major_colour;
	if (keys) return keys;
	let combination = item?.set_combination;
	if (typeof combination === 'string') {
		try {
			combination = JSON.parse(combination);
		} catch (_error) {
			return '';
		}
	}
	return combination?.major_colour || '';
}

export function attributeDisplay(item, attribute) {
	const value = item?.attributes?.[attribute];
	const major = attribute === 'Colour' && value ? majorColour(item) : '';
	return major && major !== value ? `${value} (${major})` : value;
}
