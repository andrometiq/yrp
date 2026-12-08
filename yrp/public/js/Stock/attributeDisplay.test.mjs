import assert from 'node:assert/strict';
import { attributeDisplay, majorColour } from './attributeDisplay.mjs';

const row = { attributes: { Colour: 'White', Panel: 'Front' }, set_combination: '{\n "major_colour": "Wine"\n}' };
assert.equal(attributeDisplay(row, 'Colour'), 'White (Wine)', 'colour shows the differing major colour');
assert.equal(attributeDisplay(row, 'Panel'), 'Front', 'other attributes stay plain');
assert.equal(attributeDisplay({ ...row, set_combination: { major_colour: 'White' } }, 'Colour'), 'White', 'same colour is not repeated');
assert.equal(attributeDisplay({ attributes: { Colour: 'Red' } }, 'Colour'), 'Red', 'no set combination shows the colour');
assert.equal(attributeDisplay({ attributes: {}, set_combination: { major_colour: 'Wine' } }, 'Colour'), undefined, 'blank colour stays blank');
assert.equal(majorColour({ item_keys: { major_colour: 'Navy' } }), 'Navy', 'item keys are honoured');
assert.equal(majorColour({ set_combination: 'not json' }), '', 'unparseable combination has no major colour');
console.log('attributeDisplay tests passed');
