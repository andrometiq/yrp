<template>
    <div v-if="entries.length" class="d-flex align-items-center" style="gap: 0.35rem;">
        <div class="d-flex flex-column" style="gap: 0.25rem;">
            <div v-for="entry in entries" :key="entry.uom" class="d-flex align-items-center" style="gap: 0.35rem;">
                <input
                    :class="['form-control', size === 'sm' ? 'form-control-sm' : '']"
                    type="number"
                    min="0"
                    step="0.001"
                    :aria-label="secondaryQtyLabel(entry.uom)"
                    :placeholder="secondaryQtyLabel(entry.uom)"
                    :value="rule.mandatory.length && !entry.qty ? '' : entry.qty"
                    @input="setQty(entry.uom, $event.target.value)"
                >
                <span class="text-muted text-nowrap">{{ entry.uom }}</span>
            </div>
        </div>
        <span v-if="rule.mandatory.length" class="text-danger">*</span>
    </div>
</template>

<script setup>
import { computed } from 'vue';
import { secondaryEntries, secondaryQtyLabel, secondaryRule, setSecondaryEntries } from '../secondaryQuantities.mjs';

const props = defineProps({
    cell: { type: Object, required: true },
    itemRule: { type: Object, default: null },
    fallbackUom: { type: String, default: '' },
    size: { type: String, default: '' },
});
const emit = defineEmits(['change']);

const rule = computed(() => secondaryRule(props.itemRule, props.fallbackUom));
// One box per Manage Stock UOM (else the Default); at least one Manage Stock box must be above zero.
const entries = computed(() => secondaryEntries(props.cell, rule.value));

function setQty(uom, value) {
    const qty = Math.max(Number(value) || 0, 0);
    setSecondaryEntries(props.cell, entries.value.map((entry) => (entry.uom === uom ? { ...entry, qty } : entry)));
    emit('change');
}
</script>
