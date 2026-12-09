import { describe, it, expect } from 'vitest';
import { StringHelper } from './index';

describe('StringHelper', () => {
  describe('normalizeForSearch', () => {
    it('should lowercase a string', () => {
      expect(StringHelper.normalizeForSearch('HELLO WORLD')).toBe('hello world');
      expect(StringHelper.normalizeForSearch('MiXeD cAsE')).toBe('mixed case');
    });

    it('should remove accents from characters', () => {
      expect(StringHelper.normalizeForSearch('été')).toBe('ete');
      expect(StringHelper.normalizeForSearch('naïve')).toBe('naive');
      expect(StringHelper.normalizeForSearch('café')).toBe('cafe');
      expect(StringHelper.normalizeForSearch('über')).toBe('uber');
      expect(StringHelper.normalizeForSearch('ñandú')).toBe('nandu');
    });

    it('should handle mixed case and accents together', () => {
      expect(StringHelper.normalizeForSearch('ÉTÉ Naïve')).toBe('ete naive');
      expect(StringHelper.normalizeForSearch('Café Über')).toBe('cafe uber');
    });

    it('should handle empty string', () => {
      expect(StringHelper.normalizeForSearch('')).toBe('');
    });

    it('should handle string with only spaces', () => {
      expect(StringHelper.normalizeForSearch('   ')).toBe('   ');
    });

    it('should handle string with numbers and special characters', () => {
      expect(StringHelper.normalizeForSearch('Hello123!@#')).toBe('hello123!@#');
      expect(StringHelper.normalizeForSearch('Test-Email@domain.com')).toBe('test-email@domain.com');
    });

    it('should handle string with multiple consecutive accents', () => {
      expect(StringHelper.normalizeForSearch('cœur')).toBe('coeur');
      expect(StringHelper.normalizeForSearch('FELINÆ')).toBe('felinae');
      expect(StringHelper.normalizeForSearch('naïve')).toBe('naive');
    });

    it('should handle various European characters', () => {
      expect(StringHelper.normalizeForSearch('àáâãäå')).toBe('aaaaaa');
      expect(StringHelper.normalizeForSearch('èéêë')).toBe('eeee');
      expect(StringHelper.normalizeForSearch('ìíîï')).toBe('iiii');
      expect(StringHelper.normalizeForSearch('òóôõö')).toBe('ooooo');
      expect(StringHelper.normalizeForSearch('ùúûü')).toBe('uuuu');
      expect(StringHelper.normalizeForSearch('ýÿ')).toBe('yy');
      expect(StringHelper.normalizeForSearch('ç')).toBe('c');
    });
  });

  describe('search', () => {
    const people = (...names: string[]) => names.map((name) => StringHelper.toSearchable(name, name));

    it('puts first the texts starting with the query, then the words starting with it', () => {
      const searchables = people('Adele Martin', 'Daniel Petit', 'Jean Lefebvre', 'Lysiane Roux');

      expect(StringHelper.search(searchables, 'l')).toEqual([
        'Lysiane Roux',
        'Jean Lefebvre',
        'Adele Martin',
        'Daniel Petit',
      ]);
    });

    it('starts the words of an address at its dots, dashes and @', () => {
      const searchables = [
        StringHelper.toSearchable('jdupont', null, 'jdupont@example.com'),
        StringHelper.toSearchable('jean.dupont', null, 'jean.dupont@example.com'),
        StringHelper.toSearchable('marie-dupont', 'Marie', 'marie-dupont@example.com'),
      ];

      expect(StringHelper.search(searchables, 'dupont')).toEqual(['jean.dupont', 'marie-dupont', 'jdupont']);
      expect(StringHelper.search(searchables, 'dupont@ex')).toEqual(['jean.dupont', 'marie-dupont', 'jdupont']);
    });

    it('needs every word of the query, in any text, case and accents aside', () => {
      const searchables = [
        StringHelper.toSearchable('bob', 'Bob Léger', 'bob@example.com'),
        StringHelper.toSearchable('ana', 'Ana', 'leger@example.org'),
      ];

      expect(StringHelper.search(searchables, 'LÉGER')).toEqual(['ana', 'bob']);
      expect(StringHelper.search(searchables, 'leger  bob')).toEqual(['bob']);
      expect(StringHelper.search(searchables, 'leger carol')).toEqual([]);
    });

    it('keeps the given order among matches as good, and everything for an empty query', () => {
      const searchables = people('Lucie', 'Laure', 'Léa');

      expect(StringHelper.search(searchables, 'l')).toEqual(['Lucie', 'Laure', 'Léa']);
      expect(StringHelper.search(searchables, '  ')).toEqual(['Lucie', 'Laure', 'Léa']);
    });
  });
});
